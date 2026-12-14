"""安全工作区文件读取器测试。"""

import os

import pytest

from forge.workspaces import (
    WorkspaceCodeSearcher,
    WorkspaceFileDecodeError,
    WorkspaceFileNotFoundError,
    WorkspaceFileReader,
    WorkspaceFileTooLargeError,
    WorkspaceNotFoundError,
    WorkspacePathError,
    WorkspaceRegistry,
    WorkspaceRootUnavailableError,
    WorkspaceSecureOpenUnavailableError,
    WorkspaceSpecialFileError,
)


def make_reader(root, *, max_read_bytes: int = 1024):
    root.mkdir()
    registry = WorkspaceRegistry()
    workspace = registry.register(root, name="reader-test")
    return registry, workspace, WorkspaceFileReader(
        registry,
        max_read_bytes=max_read_bytes,
    )


def make_searcher(
    root,
    *,
    max_file_bytes: int = 1024,
    max_total_bytes: int = 16_384,
    max_files: int = 500,
    max_depth: int = 16,
):
    """创建具有小型可控资源预算的工作区搜索器。"""
    root.mkdir(parents=True, exist_ok=True)
    registry = WorkspaceRegistry()
    workspace = registry.register(root, name="search-test")
    searcher = WorkspaceCodeSearcher(
        registry,
        max_file_bytes=max_file_bytes,
        max_total_bytes=max_total_bytes,
        max_files=max_files,
        max_depth=max_depth,
    )
    return registry, workspace, searcher


def test_search_finds_literal_text_with_relative_path_and_location(tmp_path) -> None:
    root = tmp_path / "project"
    src = root / "src"
    src.mkdir(parents=True)
    (root / "README.md").write_text("Forge agent\n", encoding="utf-8")
    (src / "runtime.py").write_text(
        "def run():\n    return 'FORGE'\n",
        encoding="utf-8",
    )
    _, workspace, searcher = make_searcher(root)

    result = searcher.search(workspace.workspace_id, "forge")

    assert [(match.path, match.line_number, match.column_number) for match in result.matches] == [
        ("README.md", 1, 1),
        ("src/runtime.py", 2, 13),
    ]
    assert result.files_scanned == 2
    assert result.bytes_scanned == len(b"Forge agent\n") + len(b"def run():\n    return 'FORGE'\n")
    assert result.truncated is False
    assert result.truncation_reasons == ()


def test_search_supports_case_sensitive_literal_matching(tmp_path) -> None:
    root = tmp_path / "project"
    root.mkdir()
    (root / "sample.txt").write_text("Forge forge", encoding="utf-8")
    _, workspace, searcher = make_searcher(root)

    result = searcher.search(workspace.workspace_id, "forge", case_sensitive=True)

    assert len(result.matches) == 1
    assert result.matches[0].column_number == 7


def test_search_excludes_credentials_and_generated_directories(tmp_path) -> None:
    root = tmp_path / "project"
    root.mkdir()
    (root / ".env").write_text("needle", encoding="utf-8")
    (root / ".env.local").write_text("needle", encoding="utf-8")
    (root / "id_rsa").write_text("needle", encoding="utf-8")
    (root / "private.pem").write_text("needle", encoding="utf-8")
    for directory in (".git", "node_modules", ".venv"):
        generated = root / directory
        generated.mkdir()
        (generated / "ignored.txt").write_text("needle", encoding="utf-8")
    github = root / ".github"
    github.mkdir()
    (github / "workflow.yml").write_text("needle", encoding="utf-8")
    _, workspace, searcher = make_searcher(root)

    result = searcher.search(workspace.workspace_id, "needle")

    assert [match.path for match in result.matches] == [".github/workflow.yml"]


def test_search_never_follows_symlinks_or_opens_special_files(tmp_path) -> None:
    root = tmp_path / "project"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("needle", encoding="utf-8")
    try:
        (root / "linked-directory").symlink_to(outside, target_is_directory=True)
        (root / "linked-file").symlink_to(outside / "secret.txt")
    except (NotImplementedError, OSError) as error:
        pytest.skip(f"当前环境不支持符号链接：{error}")
    if hasattr(os, "mkfifo"):
        os.mkfifo(root / "named-pipe")
    _, workspace, searcher = make_searcher(root)

    result = searcher.search(workspace.workspace_id, "needle")

    assert result.matches == ()
    assert result.truncated is False


def test_search_reports_file_count_and_file_size_limits(tmp_path) -> None:
    root = tmp_path / "project"
    root.mkdir()
    (root / "a.txt").write_text("needle", encoding="utf-8")
    (root / "b.txt").write_text("needle", encoding="utf-8")
    registry, workspace, searcher = make_searcher(root, max_files=1)

    result = searcher.search(workspace.workspace_id, "needle")

    assert len(result.matches) == 1
    assert result.truncated is True
    assert "file_count_limit" in result.truncation_reasons

    small_budget = WorkspaceCodeSearcher(
        registry,
        max_file_bytes=4,
        max_total_bytes=16,
    )
    limited = small_budget.search(workspace.workspace_id, "needle")
    assert limited.matches == ()
    assert limited.skipped_files == 2
    assert "file_size_limit" in limited.truncation_reasons


def test_search_reports_total_byte_depth_and_result_limits(tmp_path) -> None:
    root = tmp_path / "project"
    nested = root / "one" / "two"
    nested.mkdir(parents=True)
    (root / "a.txt").write_text("hit!", encoding="utf-8")
    (root / "b.txt").write_text("hit!", encoding="utf-8")
    (nested / "c.txt").write_text("hit!", encoding="utf-8")
    registry, workspace, searcher = make_searcher(root, max_total_bytes=4)

    byte_limited = searcher.search(workspace.workspace_id, "hit")
    assert byte_limited.bytes_scanned == 4
    assert "total_byte_limit" in byte_limited.truncation_reasons

    depth_limited = WorkspaceCodeSearcher(
        registry,
        max_total_bytes=64,
        max_depth=1,
    ).search(workspace.workspace_id, "hit")
    assert "depth_limit" in depth_limited.truncation_reasons

    result_limited = WorkspaceCodeSearcher(
        registry,
        max_total_bytes=64,
    ).search(workspace.workspace_id, "hit", max_results=1)
    assert len(result_limited.matches) == 1
    assert "result_limit" in result_limited.truncation_reasons


def test_search_validates_query_and_fails_closed_without_dir_fd(tmp_path, monkeypatch) -> None:
    root = tmp_path / "project"
    registry, workspace, searcher = make_searcher(root)

    with pytest.raises(ValueError):
        searcher.search(workspace.workspace_id, "")
    with pytest.raises(ValueError):
        searcher.search(workspace.workspace_id, "line\nbreak")
    with pytest.raises(ValueError):
        searcher.search(workspace.workspace_id, "needle", max_results=51)

    monkeypatch.setattr(os, "supports_dir_fd", set())
    with pytest.raises(WorkspaceSecureOpenUnavailableError):
        searcher.search(workspace.workspace_id, "needle")


def test_reader_reads_bytes_and_utf8_text_from_registered_workspace(tmp_path) -> None:
    root = tmp_path / "project"
    registry, workspace, reader = make_reader(root)
    (root / "hello.txt").write_text("你好，Forge", encoding="utf-8")
    (root / "binary.bin").write_bytes(b"\x00\x01\xff")

    assert reader.read_text(workspace.workspace_id, "hello.txt") == "你好，Forge"
    assert reader.read_bytes(workspace.workspace_id, "binary.bin") == b"\x00\x01\xff"
    assert reader.max_read_bytes == 1024
    assert registry.get(workspace.workspace_id) == workspace


def test_reader_rejects_symlink_files_and_directories(tmp_path) -> None:
    root = tmp_path / "project"
    registry, workspace, reader = make_reader(root)
    target = root / "real"
    target.mkdir()
    (target / "file.txt").write_text("content", encoding="utf-8")
    file_link = root / "file-link"
    directory_link = root / "directory-link"
    try:
        file_link.symlink_to(target / "file.txt")
        directory_link.symlink_to(target, target_is_directory=True)
    except (NotImplementedError, OSError) as error:
        pytest.skip(f"当前环境不支持符号链接：{error}")

    with pytest.raises(WorkspacePathError):
        reader.read_bytes(workspace.workspace_id, "file-link")
    with pytest.raises(WorkspacePathError):
        reader.read_bytes(workspace.workspace_id, "directory-link/file.txt")
    assert registry.get(workspace.workspace_id) == workspace


def test_reader_rejects_fifo_without_blocking(tmp_path) -> None:
    root = tmp_path / "project"
    _, workspace, reader = make_reader(root)
    if not hasattr(os, "mkfifo"):
        pytest.skip("当前平台不支持 FIFO")

    os.mkfifo(root / "named-pipe")

    with pytest.raises(WorkspaceSpecialFileError):
        reader.read_bytes(workspace.workspace_id, "named-pipe")


def test_reader_rejects_directories_and_missing_files(tmp_path) -> None:
    root = tmp_path / "project"
    _, workspace, reader = make_reader(root)
    (root / "folder").mkdir()

    with pytest.raises(WorkspaceSpecialFileError):
        reader.read_bytes(workspace.workspace_id, "folder")
    with pytest.raises(WorkspaceFileNotFoundError):
        reader.read_bytes(workspace.workspace_id, "missing.txt")


def test_reader_enforces_byte_limit_before_and_during_read(tmp_path) -> None:
    root = tmp_path / "project"
    _, workspace, reader = make_reader(root, max_read_bytes=4)
    (root / "large.txt").write_bytes(b"12345")
    (root / "small.txt").write_bytes(b"1234")

    with pytest.raises(WorkspaceFileTooLargeError):
        reader.read_bytes(workspace.workspace_id, "large.txt")
    assert reader.read_bytes(workspace.workspace_id, "small.txt") == b"1234"


def test_reader_rejects_invalid_text_encoding(tmp_path) -> None:
    root = tmp_path / "project"
    _, workspace, reader = make_reader(root)
    (root / "invalid.txt").write_bytes(b"\xff\xfe")

    with pytest.raises(WorkspaceFileDecodeError):
        reader.read_text(workspace.workspace_id, "invalid.txt")
    with pytest.raises(ValueError, match="不支持"):
        reader.read_text(workspace.workspace_id, "invalid.txt", encoding="not-a-codec")


def test_reader_rejects_workspace_root_replaced_by_another_directory(tmp_path) -> None:
    root = tmp_path / "project"
    _, workspace, reader = make_reader(root)
    root.rename(tmp_path / "original-project")
    root.mkdir()
    (root / "new.txt").write_text("not the registered root", encoding="utf-8")

    with pytest.raises(WorkspaceRootUnavailableError):
        reader.read_bytes(workspace.workspace_id, "new.txt")


def test_reader_rejects_workspace_root_replaced_after_registration(tmp_path) -> None:
    root = tmp_path / "project"
    registry, workspace, reader = make_reader(root)
    (root / "authorized.txt").write_text("old", encoding="utf-8")
    original = tmp_path / "original-project"
    root.rename(original)
    root.mkdir()
    (root / "unauthorized.txt").write_text("new", encoding="utf-8")

    with pytest.raises(WorkspaceRootUnavailableError):
        reader.read_bytes(workspace.workspace_id, "unauthorized.txt")
    assert registry.get(workspace.workspace_id) == workspace


def test_reader_fails_closed_when_dir_fd_support_is_unavailable(
    tmp_path,
    monkeypatch,
) -> None:
    root = tmp_path / "project"
    registry, workspace, reader = make_reader(root)
    monkeypatch.setattr(os, "supports_dir_fd", set())

    with pytest.raises(WorkspaceSecureOpenUnavailableError):
        reader.read_bytes(workspace.workspace_id, "file.txt")
    assert registry.get(workspace.workspace_id) == workspace


def test_reader_requires_registered_workspace_and_valid_configuration(tmp_path) -> None:
    root = tmp_path / "project"
    registry, workspace, _ = make_reader(root)

    with pytest.raises(ValueError):
        WorkspaceFileReader(registry, max_read_bytes=0)
    with pytest.raises(ValueError):
        WorkspaceFileReader(registry, max_read_bytes=True)
    with pytest.raises(WorkspacePathError):
        WorkspaceFileReader(registry).read_bytes(
            workspace.workspace_id,
            "../outside.txt",
        )
    registry.unregister(workspace.workspace_id)
    with pytest.raises(WorkspaceNotFoundError):
        WorkspaceFileReader(registry).read_bytes(workspace.workspace_id, "file.txt")
