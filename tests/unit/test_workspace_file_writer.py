"""安全工作区文件写入器测试。"""

import hashlib
import os

import pytest

from forge.workspaces import (
    WorkspaceFileExistsError,
    WorkspaceFileNotFoundError,
    WorkspaceFileWriter,
    WorkspacePathError,
    WorkspaceRegistry,
    WorkspaceSecureOpenUnavailableError,
    WorkspaceSpecialFileError,
    WorkspaceWriteTooLargeError,
)


def make_writer(root, *, max_write_bytes: int = 1024):
    """创建具有可控写入上限的工作区文件写入器。"""
    root.mkdir(parents=True, exist_ok=True)
    registry = WorkspaceRegistry()
    workspace = registry.register(root, name="writer-test")
    return registry, workspace, WorkspaceFileWriter(
        registry,
        max_write_bytes=max_write_bytes,
    )


def test_writer_creates_utf8_file_and_returns_content_digest(tmp_path) -> None:
    root = tmp_path / "project"
    (root / "src").mkdir(parents=True)
    _, workspace, writer = make_writer(root)

    result = writer.write_text(workspace.workspace_id, "src/新文件.py", "print('你好')\n")

    written = (root / "src" / "新文件.py")
    assert written.read_text(encoding="utf-8") == "print('你好')\n"
    assert result.path == "src/新文件.py"
    assert result.bytes_written == len("print('你好')\n".encode("utf-8"))
    assert result.sha256 == hashlib.sha256(
        "print('你好')\n".encode("utf-8")
    ).hexdigest()
    assert result.created is True
    assert (written.stat().st_mode & 0o777) == 0o600


def test_writer_requires_explicit_overwrite_and_replaces_existing_file(tmp_path) -> None:
    root = tmp_path / "project"
    root.mkdir()
    target = root / "main.py"
    target.write_text("before\n", encoding="utf-8")
    _, workspace, writer = make_writer(root)

    with pytest.raises(WorkspaceFileExistsError):
        writer.write_text(workspace.workspace_id, "main.py", "after\n")

    assert target.read_text(encoding="utf-8") == "before\n"

    result = writer.write_text(
        workspace.workspace_id,
        "main.py",
        "after\n",
        overwrite=True,
    )

    assert target.read_text(encoding="utf-8") == "after\n"
    assert result.created is False


def test_writer_rejects_symlink_target_and_parent_directory(tmp_path) -> None:
    root = tmp_path / "project"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    secret = outside / "secret.txt"
    secret.write_text("do not touch", encoding="utf-8")
    try:
        (root / "linked-file").symlink_to(secret)
        (root / "linked-directory").symlink_to(outside, target_is_directory=True)
    except (NotImplementedError, OSError) as error:
        pytest.skip(f"当前环境不支持符号链接：{error}")
    _, workspace, writer = make_writer(root)

    with pytest.raises(WorkspaceSpecialFileError):
        writer.write_text(
            workspace.workspace_id,
            "linked-file",
            "replacement",
            overwrite=True,
        )
    with pytest.raises(WorkspacePathError):
        writer.write_text(
            workspace.workspace_id,
            "linked-directory/new.txt",
            "replacement",
        )

    assert secret.read_text(encoding="utf-8") == "do not touch"


def test_writer_rejects_credentials_and_generated_directories(tmp_path) -> None:
    root = tmp_path / "project"
    _, workspace, writer = make_writer(root)

    for path in (".env", ".env.local", "id_rsa", "private.pem", ".git/config"):
        with pytest.raises(WorkspacePathError):
            writer.write_text(workspace.workspace_id, path, "secret")
    assert not (root / ".env").exists()


def test_writer_rejects_absolute_and_traversal_paths(tmp_path) -> None:
    root = tmp_path / "project"
    _, workspace, writer = make_writer(root)

    for path in ("../outside.txt", "/tmp/outside.txt", "src/../../outside.txt"):
        with pytest.raises(WorkspacePathError):
            writer.write_text(workspace.workspace_id, path, "content")


def test_writer_enforces_utf8_byte_limit_before_creating_a_file(tmp_path) -> None:
    root = tmp_path / "project"
    _, workspace, writer = make_writer(root, max_write_bytes=4)

    with pytest.raises(WorkspaceWriteTooLargeError):
        writer.write_text(workspace.workspace_id, "large.txt", "你好")

    assert not (root / "large.txt").exists()


def test_writer_does_not_create_missing_parent_directories(tmp_path) -> None:
    root = tmp_path / "project"
    _, workspace, writer = make_writer(root)

    with pytest.raises(WorkspaceFileNotFoundError):
        writer.write_text(workspace.workspace_id, "missing/child.txt", "content")

    assert not (root / "missing").exists()


def test_writer_rejects_special_files(tmp_path) -> None:
    if not hasattr(os, "mkfifo"):
        pytest.skip("当前环境不支持 FIFO")
    root = tmp_path / "project"
    root.mkdir()
    os.mkfifo(root / "pipe")
    _, workspace, writer = make_writer(root)

    with pytest.raises(WorkspaceSpecialFileError):
        writer.write_text(
            workspace.workspace_id,
            "pipe",
            "content",
            overwrite=True,
        )


def test_writer_fails_closed_without_secure_dir_fd_support(tmp_path, monkeypatch) -> None:
    root = tmp_path / "project"
    _, workspace, writer = make_writer(root)
    monkeypatch.setattr(os, "supports_dir_fd", set())

    with pytest.raises(WorkspaceSecureOpenUnavailableError):
        writer.write_text(workspace.workspace_id, "main.py", "content")


def test_writer_rejects_invalid_workspace_and_content_types(tmp_path) -> None:
    root = tmp_path / "project"
    _, workspace, writer = make_writer(root)

    with pytest.raises(TypeError):
        writer.write_text("not-a-uuid", "main.py", "content")  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        writer.write_text(workspace.workspace_id, "main.py", b"bytes")  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        writer.write_bytes(workspace.workspace_id, "main.py", "text")  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        writer.write_text(
            workspace.workspace_id,
            "main.py",
            "content",
            overwrite=1,  # type: ignore[arg-type]
        )
