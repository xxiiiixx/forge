"""基于目录文件描述符的只读工作区文件访问。"""

import os
import stat
from os import PathLike
from uuid import UUID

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
