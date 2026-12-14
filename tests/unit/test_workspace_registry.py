"""工作区登记、路径规范化和符号链接边界测试。"""

from pathlib import Path

import pytest

from forge.workspaces import (
    WorkspaceConflictError,
    WorkspaceNotFoundError,
    WorkspacePathError,
    WorkspaceRegistrationError,
    WorkspaceRegistry,
    WorkspaceRootUnavailableError,
)


def make_registry(root: Path, *, name: str = "forge"):
    """创建测试工作区并返回登记表和工作区快照。"""
    registry = WorkspaceRegistry()
    workspace = registry.register(root, name=name)
    return registry, workspace


def test_register_normalizes_root_and_resolves_relative_paths(tmp_path) -> None:
    root = tmp_path / "project"
    root.mkdir()
    (root / "src").mkdir()
    registry, workspace = make_registry(root)

    resolved = registry.resolve_path(workspace.workspace_id, "src/main.py")
    missing = registry.resolve_path(workspace.workspace_id, "src/new_module.py")

    assert workspace.root_path == root.resolve()
    assert resolved == (root / "src" / "main.py").resolve()
    assert missing == root / "src" / "new_module.py"
    assert registry.resolve_path(workspace.workspace_id, ".") == root.resolve()


def test_register_accepts_root_symlink_but_stores_canonical_directory(tmp_path) -> None:
    root = tmp_path / "real-project"
    root.mkdir()
    root_link = tmp_path / "project-link"
    try:
        root_link.symlink_to(root, target_is_directory=True)
    except (NotImplementedError, OSError) as error:
        pytest.skip(f"当前环境不支持目录符号链接：{error}")

    _, workspace = make_registry(root_link)

    assert workspace.root_path == root.resolve()
    assert workspace.root_path != root_link


def test_registry_rejects_duplicate_root_and_case_insensitive_name(tmp_path) -> None:
    first_root = tmp_path / "first"
    second_root = tmp_path / "second"
    first_root.mkdir()
    second_root.mkdir()
    registry = WorkspaceRegistry()
    first = registry.register(first_root, name="Forge")

    with pytest.raises(WorkspaceConflictError, match="根目录"):
        registry.register(first_root, name="another-name")
    with pytest.raises(WorkspaceConflictError, match="名称"):
        registry.register(second_root, name="forge")

    assert registry.list() == (first,)
    assert registry.get(first.workspace_id) == first


@pytest.mark.parametrize(
    "relative_path",
    [
        "../secret.txt",
        "src/../../secret.txt",
        "src\\..\\secret.txt",
        "/etc/passwd",
        "C:\\Windows\\system.ini",
        "C:relative\\file.txt",
        "\\\\server\\share\\secret.txt",
        "\\rooted\\file.txt",
        "secrets:private",
        "",
        "   ",
        "bad\x00path",
    ],
)
def test_resolver_rejects_absolute_traversal_and_ambiguous_paths(
    tmp_path,
    relative_path: str,
) -> None:
    root = tmp_path / "project"
    root.mkdir()
    registry, workspace = make_registry(root)

    with pytest.raises(WorkspacePathError):
        registry.resolve_path(workspace.workspace_id, relative_path)


def test_resolver_rejects_symlink_escape(tmp_path) -> None:
    root = tmp_path / "project"
    outside = tmp_path / "outside"
    root.mkdir()
    outside.mkdir()
    (outside / "secret.txt").write_text("secret", encoding="utf-8")
    escape = root / "outside-link"
    try:
        escape.symlink_to(outside, target_is_directory=True)
    except (NotImplementedError, OSError) as error:
        pytest.skip(f"当前环境不支持符号链接：{error}")

    registry, workspace = make_registry(root)

    with pytest.raises(WorkspacePathError, match="超出授权工作区"):
        registry.resolve_path(workspace.workspace_id, "outside-link/secret.txt")


def test_resolver_allows_symlink_that_stays_inside_workspace(tmp_path) -> None:
    root = tmp_path / "project"
    target = root / "real"
    root.mkdir()
    target.mkdir()
    (target / "file.txt").write_text("inside", encoding="utf-8")
    link = root / "alias"
    try:
        link.symlink_to(target, target_is_directory=True)
    except (NotImplementedError, OSError) as error:
        pytest.skip(f"当前环境不支持符号链接：{error}")

    registry, workspace = make_registry(root)

    assert registry.resolve_path(workspace.workspace_id, "alias/file.txt") == (
        target / "file.txt"
    ).resolve()


def test_resolver_rejects_workspace_root_replaced_by_new_directory(tmp_path) -> None:
    root = tmp_path / "project"
    root.mkdir()
    registry, workspace = make_registry(root)
    root.rename(tmp_path / "original-project")
    root.mkdir()

    with pytest.raises(WorkspaceRootUnavailableError):
        registry.resolve_path(workspace.workspace_id, "new-file.txt")


def test_resolver_rejects_workspace_root_replaced_by_symlink(tmp_path) -> None:
    root = tmp_path / "project"
    outside = tmp_path / "outside"
    root.mkdir()
    outside.mkdir()
    registry, workspace = make_registry(root)
    root.rename(tmp_path / "original-project")
    try:
        root.symlink_to(outside, target_is_directory=True)
    except (NotImplementedError, OSError) as error:
        pytest.skip(f"当前环境不支持符号链接：{error}")

    with pytest.raises(WorkspaceRootUnavailableError):
        registry.resolve_path(workspace.workspace_id, "secret.txt")


def test_registry_requires_existing_directory_and_supports_unregister(tmp_path) -> None:
    registry = WorkspaceRegistry()
    missing = tmp_path / "missing"
    file_path = tmp_path / "file.txt"
    file_path.write_text("not a directory", encoding="utf-8")

    with pytest.raises(WorkspaceRegistrationError):
        registry.register(missing)
    with pytest.raises(WorkspaceRegistrationError):
        registry.register(file_path)

    root = tmp_path / "project"
    root.mkdir()
    workspace = registry.register(root)
    removed = registry.unregister(workspace.workspace_id)

    assert removed == workspace
    assert registry.list() == ()
    with pytest.raises(WorkspaceNotFoundError):
        registry.get(workspace.workspace_id)
