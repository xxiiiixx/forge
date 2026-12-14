"""基于目录文件描述符的只读工作区文件访问。"""

import hashlib
import os
import re
import stat
from os import PathLike
from uuid import UUID, uuid4

from pydantic import Field

from forge.base import ImmutableModel
from forge.workspaces.registry import (
    Workspace,
    WorkspaceError,
    WorkspaceFileNotFoundError,
    WorkspacePathError,
    WorkspacePathResolver,
    WorkspaceRegistry,
    WorkspaceRootUnavailableError,
    WorkspaceSecureOpenUnavailableError,
)


class WorkspaceFileTooLargeError(WorkspaceError, ValueError):
    """文件超过读取器配置的最大字节数。"""


class WorkspaceSpecialFileError(WorkspacePathError):
    """目标不是普通文件，拒绝读取设备、目录、FIFO 或套接字。"""


class WorkspaceFileDecodeError(WorkspaceError, UnicodeError):
    """文件内容不能按指定字符编码解码。"""


class WorkspaceSearchMatch(ImmutableModel):
    """一次字面文本匹配；路径始终相对于已授权工作区根目录。"""

    path: str = Field(min_length=1, description="工作区内相对文件路径")
    line_number: int = Field(ge=1, strict=True, description="从 1 开始的行号")
    column_number: int = Field(ge=1, strict=True, description="从 1 开始的字符列号")
    text: str = Field(max_length=242, description="最多 240 个字符的匹配行片段")


class WorkspaceSearchResult(ImmutableModel):
    """有明确资源上限的工作区搜索结果。"""

    matches: tuple[WorkspaceSearchMatch, ...] = Field(description="按路径和行号排序的匹配项")
    files_scanned: int = Field(ge=0, strict=True, description="成功解码并搜索的文本文件数")
    skipped_files: int = Field(ge=0, strict=True, description="因大小、编码或文件状态跳过的文件数")
    bytes_scanned: int = Field(ge=0, strict=True, description="实际读取的文件字节数")
    truncated: bool = Field(description="是否因资源上限或访问错误而提前结束/跳过内容")
    truncation_reasons: tuple[str, ...] = Field(description="触发的限制或不完整扫描原因")


class WorkspaceFileReader:
    """通过 openat 风格的目录文件描述符读取已登记工作区中的普通文件。

    所有路径组件都使用 O_NOFOLLOW 打开，因此本读取器会拒绝符号链接，
    包括指向工作区内部的符号链接。目录文件描述符链避免了先 resolve 再
    open 的符号链接替换窗口；但可移植的 openat 方式不能阻止攻击者并发
    重命名已打开目录，因此工作区目录不得由不可信进程同时修改。
    """

    _DEFAULT_MAX_READ_BYTES = 1_048_576
    _MAX_CONFIGURED_READ_BYTES = 16 * 1_048_576
    _READ_CHUNK_BYTES = 64 * 1_024

    def __init__(
        self,
        registry: WorkspaceRegistry,
        *,
        max_read_bytes: int = _DEFAULT_MAX_READ_BYTES,
    ) -> None:
        if not isinstance(registry, WorkspaceRegistry):
            raise TypeError("registry 必须是 WorkspaceRegistry 实例")
        if (
            isinstance(max_read_bytes, bool)
            or not isinstance(max_read_bytes, int)
            or not 1 <= max_read_bytes <= self._MAX_CONFIGURED_READ_BYTES
        ):
            raise ValueError(
                f"max_read_bytes 必须在 1 到 {self._MAX_CONFIGURED_READ_BYTES} 之间"
            )

        self._registry = registry
        self._max_read_bytes = max_read_bytes

    @property
    def max_read_bytes(self) -> int:
        """返回单次读取允许的最大字节数。"""
        return self._max_read_bytes

    def read_bytes(
        self,
        workspace_id: UUID,
        relative_path: str | PathLike[str],
    ) -> bytes:
        """读取授权工作区中的普通文件，超限或特殊文件一律拒绝。"""
        if not isinstance(workspace_id, UUID):
            raise TypeError("workspace_id 必须是 UUID")
        parts = WorkspacePathResolver.relative_parts(relative_path)
        if not parts:
            raise WorkspacePathError("必须指定工作区内的普通文件路径")

        # 保持登记锁直到文件已读取，避免读取期间并发注销工作区。
        with self._registry.access(workspace_id) as workspace:
            return self._read_registered_file(workspace, parts)

    def read_text(
        self,
        workspace_id: UUID,
        relative_path: str | PathLike[str],
        *,
        encoding: str = "utf-8",
    ) -> str:
        """读取文本文件；解码错误不会被替换字符静默掩盖。"""
        if not isinstance(encoding, str) or not encoding.strip():
            raise ValueError("encoding 必须是非空字符串")
        try:
            return self.read_bytes(workspace_id, relative_path).decode(encoding)
        except LookupError as error:
            raise ValueError(f"不支持的字符编码：{encoding}") from error
        except UnicodeDecodeError as error:
            raise WorkspaceFileDecodeError("文件内容无法按指定编码解码") from error

    def _read_registered_file(
        self,
        workspace: Workspace,
        parts: tuple[str, ...],
    ) -> bytes:
        """逐级打开目录并读取最终文件；整个过程不跟随任何符号链接。"""
        self._require_secure_open_support()
        directory_flags = (
            os.O_RDONLY
            | os.O_DIRECTORY
            | os.O_NOFOLLOW
            | getattr(os, "O_CLOEXEC", 0)
        )
        file_flags = (
            os.O_RDONLY
            | os.O_NOFOLLOW
            | os.O_NONBLOCK
            | getattr(os, "O_CLOEXEC", 0)
        )

        directory_fds: list[int] = []
        file_fd: int | None = None
        try:
            directory_fds.append(self._open_root_directory(workspace, directory_flags))
            for component in parts[:-1]:
                try:
                    entry = os.stat(
                        component,
                        dir_fd=directory_fds[-1],
                        follow_symlinks=False,
                    )
                except FileNotFoundError as error:
                    raise WorkspaceFileNotFoundError("工作区路径组件不存在") from error
                except OSError as error:
                    raise WorkspacePathError("无法检查工作区路径组件") from error
                if not stat.S_ISDIR(entry.st_mode):
                    raise WorkspacePathError("工作区路径组件必须是普通目录，不能是符号链接")

                try:
                    next_fd = os.open(
                        component,
                        directory_flags,
                        dir_fd=directory_fds[-1],
                    )
                except FileNotFoundError as error:
                    raise WorkspaceFileNotFoundError("工作区路径组件不存在") from error
                except OSError as error:
                    raise WorkspacePathError(
                        "工作区路径组件无法通过 no-follow 方式打开"
                    ) from error
                opened_directory = os.fstat(next_fd)
                if (
                    opened_directory.st_dev != entry.st_dev
                    or opened_directory.st_ino != entry.st_ino
                ):
                    os.close(next_fd)
                    raise WorkspacePathError("工作区路径组件在打开期间发生替换")
                directory_fds.append(next_fd)

            try:
                entry = os.stat(
                    parts[-1],
                    dir_fd=directory_fds[-1],
                    follow_symlinks=False,
                )
            except FileNotFoundError as error:
                raise WorkspaceFileNotFoundError("工作区文件不存在") from error
            except OSError as error:
                raise WorkspacePathError("无法检查工作区文件") from error
            if not stat.S_ISREG(entry.st_mode):
                raise WorkspaceSpecialFileError("只允许读取普通文件")

            try:
                file_fd = os.open(
                    parts[-1],
                    file_flags,
                    dir_fd=directory_fds[-1],
                )
            except FileNotFoundError as error:
                raise WorkspaceFileNotFoundError("工作区文件不存在") from error
            except OSError as error:
                raise WorkspacePathError("文件无法通过安全路径边界打开") from error

            metadata = os.fstat(file_fd)
            if (
                not stat.S_ISREG(metadata.st_mode)
                or metadata.st_dev != entry.st_dev
                or metadata.st_ino != entry.st_ino
            ):
                raise WorkspacePathError("工作区文件在安全打开期间发生替换")
            if metadata.st_size > self._max_read_bytes:
                raise WorkspaceFileTooLargeError("文件超过允许的读取字节数")

            content = bytearray()
            while len(content) <= self._max_read_bytes:
                remaining = self._max_read_bytes + 1 - len(content)
                chunk = os.read(file_fd, min(self._READ_CHUNK_BYTES, remaining))
                if not chunk:
                    break
                content.extend(chunk)
            if len(content) > self._max_read_bytes:
                raise WorkspaceFileTooLargeError("文件读取期间增长并超过字节数限制")
            return bytes(content)
        finally:
            try:
                if file_fd is not None:
                    os.close(file_fd)
            finally:
                for directory_fd in reversed(directory_fds):
                    os.close(directory_fd)

    @staticmethod
    def _require_secure_open_support() -> None:
        """平台缺少目录文件描述符或 no-follow 能力时直接拒绝。"""
        required_flags = ("O_DIRECTORY", "O_NOFOLLOW", "O_NONBLOCK")
        supports_dir_fd = getattr(os, "supports_dir_fd", set())
        if (
            os.name != "posix"
            or os.open not in supports_dir_fd
            or os.stat not in supports_dir_fd
            or os.stat not in getattr(os, "supports_follow_symlinks", set())
            or any(not hasattr(os, flag) for flag in required_flags)
        ):
            raise WorkspaceSecureOpenUnavailableError(
                "当前平台不支持安全的目录文件描述符打开，已拒绝文件访问"
            )

    @staticmethod
    def _open_root_directory(workspace: Workspace, flags: int) -> int:
        """逐级 no-follow 打开根目录，并核对登记时的设备和 inode。"""
        root = os.fspath(workspace.root_path)
        if not isinstance(root, str) or not root.startswith("/"):
            raise WorkspaceRootUnavailableError("安全文件访问仅支持 POSIX 绝对路径根目录")

        try:
            current_fd = os.open("/", flags)
        except OSError as error:
            raise WorkspaceRootUnavailableError("无法安全打开文件系统根目录") from error

        try:
            for component in root.split("/"):
                if not component:
                    continue
                entry = os.stat(component, dir_fd=current_fd, follow_symlinks=False)
                if not stat.S_ISDIR(entry.st_mode):
                    raise WorkspaceRootUnavailableError(
                        "工作区根目录路径包含非目录或符号链接组件"
                    )
                next_fd = os.open(component, flags, dir_fd=current_fd)
                opened_directory = os.fstat(next_fd)
                if (
                    opened_directory.st_dev != entry.st_dev
                    or opened_directory.st_ino != entry.st_ino
                ):
                    os.close(next_fd)
                    raise WorkspaceRootUnavailableError(
                        "工作区根目录组件在打开期间发生替换"
                    )
                os.close(current_fd)
                current_fd = next_fd
            metadata = os.fstat(current_fd)
            if (
                metadata.st_dev != workspace.root_device
                or metadata.st_ino != workspace.root_inode
            ):
                raise WorkspaceRootUnavailableError("工作区根目录已被替换")
            return current_fd
        except (OSError, WorkspaceRootUnavailableError) as error:
            os.close(current_fd)
            if isinstance(error, WorkspaceRootUnavailableError):
                raise
            raise WorkspaceRootUnavailableError(
                "工作区根目录组件不可访问或已被符号链接替换"
            ) from error


class WorkspaceFileExistsError(WorkspacePathError):
    """目标文件已存在，而调用方未显式允许覆盖。"""


class WorkspaceWriteTooLargeError(WorkspaceFileTooLargeError):
    """写入内容超过写入器配置的最大字节数。"""


class WorkspaceWriteResult(ImmutableModel):
    """一次原子工作区文件写入的审计摘要。"""

    path: str = Field(min_length=1, description="工作区内相对文件路径")
    bytes_written: int = Field(ge=0, strict=True, description="写入的 UTF-8 字节数")
    sha256: str = Field(pattern="^[0-9a-f]{64}$", description="写入内容的 SHA-256")
    created: bool = Field(description="是否创建了新文件")


class WorkspaceFileWriter:
    """通过目录文件描述符在授权工作区内原子创建或替换普通文件。

    父目录逐级使用 O_NOFOLLOW 打开；内容先写入同目录下的独占临时文件，
    fsync 后再原子链接/替换目标。不会创建父目录，也不会跟随目标符号链接。
    与读取器相同，可移植 dirfd 方案仍要求工作区目录不被不可信进程并发重命名。
    """

    _DEFAULT_MAX_WRITE_BYTES = 1_048_576
    _MAX_CONFIGURED_WRITE_BYTES = 16 * 1_048_576

    def __init__(
        self,
        registry: WorkspaceRegistry,
        *,
        max_write_bytes: int = _DEFAULT_MAX_WRITE_BYTES,
    ) -> None:
        if not isinstance(registry, WorkspaceRegistry):
            raise TypeError("registry 必须是 WorkspaceRegistry 实例")
        if (
            isinstance(max_write_bytes, bool)
            or not isinstance(max_write_bytes, int)
            or not 1 <= max_write_bytes <= self._MAX_CONFIGURED_WRITE_BYTES
        ):
            raise ValueError(
                f"max_write_bytes 必须在 1 到 {self._MAX_CONFIGURED_WRITE_BYTES} 之间"
            )
        self._registry = registry
        self._max_write_bytes = max_write_bytes

    @property
    def max_write_bytes(self) -> int:
        """返回单次写入允许的最大字节数。"""
        return self._max_write_bytes

    def write_text(
        self,
        workspace_id: UUID,
        relative_path: str | PathLike[str],
        content: str,
        *,
        overwrite: bool = False,
    ) -> WorkspaceWriteResult:
        """以 UTF-8 编码原子写入文本文件；覆盖必须由调用方显式确认。"""
        if not isinstance(content, str):
            raise TypeError("content 必须是文本")
        try:
            encoded = content.encode("utf-8")
        except UnicodeEncodeError as error:
            raise WorkspaceFileDecodeError("写入内容不能编码为 UTF-8") from error
        return self.write_bytes(
            workspace_id,
            relative_path,
            encoded,
            overwrite=overwrite,
        )

    def write_bytes(
        self,
        workspace_id: UUID,
        relative_path: str | PathLike[str],
        content: bytes,
        *,
        overwrite: bool = False,
    ) -> WorkspaceWriteResult:
        """原子写入普通文件；拒绝越界路径、敏感路径、符号链接和特殊文件。"""
        if not isinstance(workspace_id, UUID):
            raise TypeError("workspace_id 必须是 UUID")
        if not isinstance(content, bytes):
            raise TypeError("content 必须是 bytes")
        if not isinstance(overwrite, bool):
            raise TypeError("overwrite 必须是布尔值")
        if len(content) > self._max_write_bytes:
            raise WorkspaceWriteTooLargeError("写入内容超过允许的最大字节数")

        parts = WorkspacePathResolver.relative_parts(relative_path)
        if not parts:
            raise WorkspacePathError("必须指定工作区内的普通文件路径")
        if any(WorkspaceCodeSearcher._is_ignored_directory(part) for part in parts[:-1]):
            raise WorkspacePathError("拒绝写入依赖、构建、版本控制或凭据目录")
        if WorkspaceCodeSearcher._is_ignored_file(parts[-1]):
            raise WorkspacePathError("拒绝写入常见凭据或私钥文件")

        with self._registry.access(workspace_id) as workspace:
            runtime_store = self._registry.runtime_store
            if runtime_store is None:
                return self._write_registered_file(workspace, parts, content, overwrite)
            # 与多文件补丁共享 SQLite 写锁，避免普通写入插入事务中间。
            with runtime_store.workspace_patch_write_lock():
                return self._write_registered_file(workspace, parts, content, overwrite)

    def _write_registered_file(
        self,
        workspace: Workspace,
        parts: tuple[str, ...],
        content: bytes,
        overwrite: bool,
    ) -> WorkspaceWriteResult:
        """使用目录 fd 安全遍历父目录，并在同一目录内原子发布文件。"""
        WorkspaceFileReader._require_secure_open_support()
        supports_dir_fd = getattr(os, "supports_dir_fd", set())
        if (
            os.unlink not in supports_dir_fd
            or os.link not in supports_dir_fd
            or os.rename not in supports_dir_fd
        ):
            raise WorkspaceSecureOpenUnavailableError(
                "当前平台不支持安全的原子工作区写入，已拒绝文件修改"
            )

        directory_flags = (
            os.O_RDONLY
            | os.O_DIRECTORY
            | os.O_NOFOLLOW
            | getattr(os, "O_CLOEXEC", 0)
        )
        temp_flags = (
            os.O_WRONLY
            | os.O_CREAT
            | os.O_EXCL
            | os.O_NOFOLLOW
            | getattr(os, "O_CLOEXEC", 0)
        )
        directory_fds: list[int] = []
        temp_fd: int | None = None
        temp_name: str | None = None
        target_name = parts[-1]
        created = False
        try:
            directory_fds.append(
                WorkspaceFileReader._open_root_directory(workspace, directory_flags)
            )
            for component in parts[:-1]:
                try:
                    entry = os.stat(
                        component,
                        dir_fd=directory_fds[-1],
                        follow_symlinks=False,
                    )
                except FileNotFoundError as error:
                    raise WorkspaceFileNotFoundError("目标父目录不存在") from error
                except OSError as error:
                    raise WorkspacePathError("无法检查目标父目录") from error
                if not stat.S_ISDIR(entry.st_mode):
                    raise WorkspacePathError("目标父目录必须是普通目录，不能是符号链接")
                try:
                    next_fd = os.open(
                        component,
                        directory_flags,
                        dir_fd=directory_fds[-1],
                    )
                except OSError as error:
                    raise WorkspacePathError("目标父目录无法通过 no-follow 方式打开") from error
                opened = os.fstat(next_fd)
                if opened.st_dev != entry.st_dev or opened.st_ino != entry.st_ino:
                    os.close(next_fd)
                    raise WorkspacePathError("目标父目录在打开期间发生替换")
                directory_fds.append(next_fd)

            parent_fd = directory_fds[-1]
            try:
                original_entry = os.stat(
                    target_name,
                    dir_fd=parent_fd,
                    follow_symlinks=False,
                )
            except FileNotFoundError:
                original_entry = None
                created = True
            except OSError as error:
                raise WorkspacePathError("无法检查目标文件") from error

            if original_entry is not None:
                if not stat.S_ISREG(original_entry.st_mode):
                    raise WorkspaceSpecialFileError("只允许替换普通文件")
                if not overwrite:
                    raise WorkspaceFileExistsError("目标文件已存在；必须显式允许覆盖")

            temp_name = f".forge-write-{uuid4().hex}.tmp"
            try:
                temp_fd = os.open(
                    temp_name,
                    temp_flags,
                    0o600,
                    dir_fd=parent_fd,
                )
            except OSError as error:
                raise WorkspacePathError("无法在目标目录创建独占临时文件") from error

            view = memoryview(content)
            while view:
                written = os.write(temp_fd, view)
                if written <= 0:
                    raise WorkspaceError("临时文件写入未能取得进展")
                view = view[written:]
            os.fsync(temp_fd)
            temp_metadata = os.fstat(temp_fd)
            if not stat.S_ISREG(temp_metadata.st_mode) or temp_metadata.st_size != len(content):
                raise WorkspacePathError("临时文件写入后的文件身份或大小不一致")
            os.close(temp_fd)
            temp_fd = None

            # 二次检查目标身份，避免覆盖在检查期间被替换的路径项。
            try:
                current_entry = os.stat(
                    target_name,
                    dir_fd=parent_fd,
                    follow_symlinks=False,
                )
            except FileNotFoundError:
                current_entry = None
            if original_entry is None:
                if current_entry is not None:
                    raise WorkspaceFileExistsError("目标文件在写入期间被其他进程创建")
            elif (
                current_entry is None
                or current_entry.st_dev != original_entry.st_dev
                or current_entry.st_ino != original_entry.st_ino
                or not stat.S_ISREG(current_entry.st_mode)
            ):
                raise WorkspacePathError("目标文件在写入期间发生替换")

            if overwrite:
                os.rename(
                    temp_name,
                    target_name,
                    src_dir_fd=parent_fd,
                    dst_dir_fd=parent_fd,
                )
            else:
                # 同目录硬链接是原子的 no-replace 发布；若目标刚被创建则失败。
                try:
                    os.link(
                        temp_name,
                        target_name,
                        src_dir_fd=parent_fd,
                        dst_dir_fd=parent_fd,
                    )
                except FileExistsError as error:
                    raise WorkspaceFileExistsError("目标文件在写入期间被其他进程创建") from error
                os.unlink(temp_name, dir_fd=parent_fd)
            temp_name = None
            os.fsync(parent_fd)

            return WorkspaceWriteResult(
                path="/".join(parts),
                bytes_written=len(content),
                sha256=hashlib.sha256(content).hexdigest(),
                created=created,
            )
        except (WorkspaceError, OSError):
            raise
        finally:
            try:
                if temp_fd is not None:
                    os.close(temp_fd)
                if temp_name is not None and directory_fds:
                    try:
                        os.unlink(temp_name, dir_fd=directory_fds[-1])
                    except FileNotFoundError:
                        pass
            finally:
                for directory_fd in reversed(directory_fds):
                    os.close(directory_fd)

class WorkspaceCodeSearcher:
    """通过目录文件描述符递归搜索已登记工作区中的 UTF-8 文本文件。

    遍历和打开文件时均不跟随符号链接。搜索默认排除常见依赖/构建目录、
    VCS 元数据及常见凭据文件；所有扫描限制由实例配置和每次调用的
    max_results 共同约束。当前可移植 dirfd 方案仍要求工作区不被不可信
    进程并发重命名或修改。
    """

    _DEFAULT_MAX_FILE_BYTES = 1 * 1_048_576
    _MAX_CONFIGURED_FILE_BYTES = 16 * 1_048_576
    _DEFAULT_MAX_TOTAL_BYTES = 16 * 1_048_576
    _MAX_CONFIGURED_TOTAL_BYTES = 64 * 1_048_576
    _DEFAULT_MAX_FILES = 500
    _MAX_CONFIGURED_FILES = 5_000
    _DEFAULT_MAX_DEPTH = 16
    _MAX_CONFIGURED_DEPTH = 32
    _DEFAULT_MAX_RESULTS = 20
    _MAX_RESULTS = 50
    _READ_CHUNK_BYTES = 64 * 1_024
    _MAX_SNIPPET_CHARS = 240
    _MAX_DIRECTORY_ENTRIES = 10_000
    _MAX_TOTAL_DIRECTORY_ENTRIES = 50_000

    _IGNORED_DIRECTORIES = frozenset(
        {
            ".git",
            ".hg",
            ".svn",
            ".venv",
            "venv",
            "node_modules",
            "__pycache__",
            ".pytest_cache",
            ".mypy_cache",
            ".ruff_cache",
            ".tox",
            ".nox",
            ".next",
            ".turbo",
            "dist",
            "build",
            "coverage",
            ".idea",
            ".vscode",
            ".ssh",
            ".aws",
            ".azure",
            ".gnupg",
            ".kube",
        }
    )
    _IGNORED_FILENAMES = frozenset(
        {
            ".netrc",
            ".npmrc",
            ".pypirc",
            ".git-credentials",
            "id_rsa",
            "id_ed25519",
            "id_ecdsa",
            "id_dsa",
            "credentials",
            "credentials.json",
            "credentials.yml",
            "credentials.yaml",
            "secrets",
            "secrets.json",
            "secrets.yml",
            "secrets.yaml",
            "service-account.json",
            "service_account.json",
        }
    )
    _IGNORED_SUFFIXES = (".pem", ".key", ".p12", ".pfx", ".keystore")

    def __init__(
        self,
        registry: WorkspaceRegistry,
        *,
        max_file_bytes: int = _DEFAULT_MAX_FILE_BYTES,
        max_total_bytes: int = _DEFAULT_MAX_TOTAL_BYTES,
        max_files: int = _DEFAULT_MAX_FILES,
        max_depth: int = _DEFAULT_MAX_DEPTH,
    ) -> None:
        if not isinstance(registry, WorkspaceRegistry):
            raise TypeError("registry 必须是 WorkspaceRegistry 实例")
        self._validate_limit("max_file_bytes", max_file_bytes, 1, self._MAX_CONFIGURED_FILE_BYTES)
        self._validate_limit(
            "max_total_bytes",
            max_total_bytes,
            1,
            self._MAX_CONFIGURED_TOTAL_BYTES,
        )
        self._validate_limit("max_files", max_files, 1, self._MAX_CONFIGURED_FILES)
        self._validate_limit("max_depth", max_depth, 1, self._MAX_CONFIGURED_DEPTH)
        self._registry = registry
        self._max_file_bytes = max_file_bytes
        self._max_total_bytes = max_total_bytes
        self._max_files = max_files
        self._max_depth = max_depth

    def search(
        self,
        workspace_id: UUID,
        query: str,
        *,
        case_sensitive: bool = False,
        max_results: int = _DEFAULT_MAX_RESULTS,
    ) -> WorkspaceSearchResult:
        """执行大小写可选的字面文本搜索，不解释正则表达式。"""
        if not isinstance(workspace_id, UUID):
            raise TypeError("workspace_id 必须是 UUID")
        if not isinstance(query, str) or not query or query.isspace():
            raise ValueError("query 必须是非空且非纯空白文本")
        if len(query) > 256 or "\x00" in query or "\n" in query or "\r" in query:
            raise ValueError("query 最长为 256 个字符，且不能包含 NUL 或换行")
        if not isinstance(case_sensitive, bool):
            raise TypeError("case_sensitive 必须是布尔值")
        self._validate_limit("max_results", max_results, 1, self._MAX_RESULTS)

        pattern = re.compile(re.escape(query), 0 if case_sensitive else re.IGNORECASE)
        matches: list[WorkspaceSearchMatch] = []
        reasons: set[str] = set()
        state = {
            "files_considered": 0,
            "entries_seen": 0,
            "files_scanned": 0,
            "skipped_files": 0,
            "bytes_scanned": 0,
            "stop": False,
        }
        directory_flags = (
            os.O_RDONLY
            | os.O_DIRECTORY
            | os.O_NOFOLLOW
            | getattr(os, "O_CLOEXEC", 0)
        )
        file_flags = (
            os.O_RDONLY
            | os.O_NOFOLLOW
            | os.O_NONBLOCK
            | getattr(os, "O_CLOEXEC", 0)
        )

        with self._registry.access(workspace_id) as workspace:
            WorkspaceFileReader._require_secure_open_support()
            if os.scandir not in getattr(os, "supports_fd", set()):
                raise WorkspaceSecureOpenUnavailableError(
                    "当前平台不支持通过目录文件描述符扫描目录，已拒绝代码搜索"
                )
            root_fd = WorkspaceFileReader._open_root_directory(workspace, directory_flags)
            try:
                self._walk_directory(
                    root_fd,
                    (),
                    0,
                    directory_flags,
                    file_flags,
                    pattern,
                    max_results,
                    matches,
                    reasons,
                    state,
                )
            finally:
                os.close(root_fd)

        return WorkspaceSearchResult(
            matches=tuple(matches),
            files_scanned=state["files_scanned"],
            skipped_files=state["skipped_files"],
            bytes_scanned=state["bytes_scanned"],
            truncated=bool(reasons),
            truncation_reasons=tuple(sorted(reasons)),
        )

    def _walk_directory(
        self,
        directory_fd: int,
        parent_parts: tuple[str, ...],
        depth: int,
        directory_flags: int,
        file_flags: int,
        pattern: re.Pattern[str],
        max_results: int,
        matches: list[WorkspaceSearchMatch],
        reasons: set[str],
        state: dict[str, int | bool],
    ) -> None:
        """只通过已打开的目录描述符递归；任何目录项都先以 no-follow 检查。"""
        names: list[str] = []
        directory_limit_reached = False
        try:
            with os.scandir(directory_fd) as entries:
                for entry in entries:
                    if (
                        len(names) >= self._MAX_DIRECTORY_ENTRIES
                        or int(state["entries_seen"]) >= self._MAX_TOTAL_DIRECTORY_ENTRIES
                    ):
                        reasons.add("directory_entry_limit")
                        directory_limit_reached = True
                        break
                    names.append(entry.name)
                    state["entries_seen"] = int(state["entries_seen"]) + 1
        except OSError:
            reasons.add("directory_unavailable")
            return
        names.sort()

        for name in names:
            if state["stop"]:
                return
            try:
                entry = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
            except OSError:
                state["skipped_files"] = int(state["skipped_files"]) + 1
                reasons.add("entry_unavailable")
                continue

            # 链接和特殊文件不会被打开，也不会被递归跟随。
            if stat.S_ISLNK(entry.st_mode):
                continue

            if stat.S_ISDIR(entry.st_mode):
                if self._is_ignored_directory(name):
                    continue
                if depth >= self._max_depth:
                    reasons.add("depth_limit")
                    continue
                try:
                    child_fd = os.open(name, directory_flags, dir_fd=directory_fd)
                except OSError:
                    reasons.add("directory_open_failed")
                    continue
                try:
                    opened = os.fstat(child_fd)
                    if (
                        not stat.S_ISDIR(opened.st_mode)
                        or opened.st_dev != entry.st_dev
                        or opened.st_ino != entry.st_ino
                    ):
                        reasons.add("directory_changed")
                        continue
                    self._walk_directory(
                        child_fd,
                        parent_parts + (name,),
                        depth + 1,
                        directory_flags,
                        file_flags,
                        pattern,
                        max_results,
                        matches,
                        reasons,
                        state,
                    )
                finally:
                    os.close(child_fd)
                continue

            if not stat.S_ISREG(entry.st_mode) or self._is_ignored_file(name):
                continue

            if int(state["files_considered"]) >= self._max_files:
                reasons.add("file_count_limit")
                state["stop"] = True
                return
            state["files_considered"] = int(state["files_considered"]) + 1

            remaining = self._max_total_bytes - int(state["bytes_scanned"])
            if remaining <= 0:
                reasons.add("total_byte_limit")
                state["stop"] = True
                return
            if entry.st_size > self._max_file_bytes:
                state["skipped_files"] = int(state["skipped_files"]) + 1
                reasons.add("file_size_limit")
                continue
            if entry.st_size > remaining:
                state["skipped_files"] = int(state["skipped_files"]) + 1
                reasons.add("total_byte_limit")
                continue

            try:
                file_fd = os.open(name, file_flags, dir_fd=directory_fd)
            except OSError:
                state["skipped_files"] = int(state["skipped_files"]) + 1
                reasons.add("file_open_failed")
                continue
            try:
                opened = os.fstat(file_fd)
                if (
                    not stat.S_ISREG(opened.st_mode)
                    or opened.st_dev != entry.st_dev
                    or opened.st_ino != entry.st_ino
                ):
                    state["skipped_files"] = int(state["skipped_files"]) + 1
                    reasons.add("file_changed")
                    continue
                remaining = self._max_total_bytes - int(state["bytes_scanned"])
                if opened.st_size > self._max_file_bytes:
                    state["skipped_files"] = int(state["skipped_files"]) + 1
                    reasons.add("file_size_limit")
                    continue
                if opened.st_size > remaining:
                    state["skipped_files"] = int(state["skipped_files"]) + 1
                    reasons.add("total_byte_limit")
                    continue

                content = bytearray()
                while len(content) < opened.st_size:
                    chunk = os.read(
                        file_fd,
                        min(self._READ_CHUNK_BYTES, opened.st_size - len(content)),
                    )
                    if not chunk:
                        break
                    content.extend(chunk)
                state["bytes_scanned"] = int(state["bytes_scanned"]) + len(content)
                after = os.fstat(file_fd)
                if len(content) != opened.st_size or after.st_size != opened.st_size:
                    state["skipped_files"] = int(state["skipped_files"]) + 1
                    reasons.add("file_changed_during_read")
                    continue
            finally:
                os.close(file_fd)

            if b"\x00" in content:
                state["skipped_files"] = int(state["skipped_files"]) + 1
                continue
            try:
                text = bytes(content).decode("utf-8")
            except UnicodeDecodeError:
                state["skipped_files"] = int(state["skipped_files"]) + 1
                continue

            state["files_scanned"] = int(state["files_scanned"]) + 1
            relative_path = "/".join(parent_parts + (name,))
            for line_number, line in enumerate(text.splitlines(), start=1):
                match = pattern.search(line)
                if match is None:
                    continue
                matches.append(
                    WorkspaceSearchMatch(
                        path=relative_path,
                        line_number=line_number,
                        column_number=match.start() + 1,
                        text=self._line_snippet(line, match.start()),
                    )
                )
                if len(matches) >= max_results:
                    reasons.add("result_limit")
                    state["stop"] = True
                    return

        if directory_limit_reached:
            state["stop"] = True

    @classmethod
    def _line_snippet(cls, line: str, match_start: int) -> str:
        """保留匹配位置附近的上下文，避免单行超长内容撑大工具输出。"""
        if len(line) <= cls._MAX_SNIPPET_CHARS:
            return line
        start = max(0, match_start - 80)
        end = min(len(line), start + cls._MAX_SNIPPET_CHARS)
        if end - start < cls._MAX_SNIPPET_CHARS:
            start = max(0, end - cls._MAX_SNIPPET_CHARS)
        snippet = line[start:end]
        if start:
            snippet = "…" + snippet
        if end < len(line):
            snippet += "…"
        return snippet

    @staticmethod
    def _is_ignored_directory(name: str) -> bool:
        return name.casefold() in WorkspaceCodeSearcher._IGNORED_DIRECTORIES

    @classmethod
    def _is_ignored_file(cls, name: str) -> bool:
        normalized = name.casefold()
        return (
            normalized == ".env"
            or normalized.startswith(".env.")
            or normalized.startswith(".forge-write-")
            or normalized in cls._IGNORED_FILENAMES
            or normalized.endswith(cls._IGNORED_SUFFIXES)
        )

    @staticmethod
    def _validate_limit(name: str, value: int, minimum: int, maximum: int) -> None:
        if (
            isinstance(value, bool)
            or not isinstance(value, int)
            or not minimum <= value <= maximum
        ):
            raise ValueError(f"{name} 必须是 {minimum} 到 {maximum} 之间的整数")

