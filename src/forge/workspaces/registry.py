"""用户显式登记的工作区及其路径边界校验。"""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from os import PathLike, fspath
from pathlib import Path, PurePosixPath, PureWindowsPath
from threading import RLock
from uuid import UUID, uuid4

from pydantic import Field, field_validator

from forge.base import ImmutableModel
from forge.persistence.runtime_store import (
    SQLiteRuntimeStore,
    WorkspaceRegistrationConflictError,
    WorkspaceRegistrationRecord,
)
from forge.validation import normalize_utc_timestamp, validate_trimmed_name


class WorkspaceError(RuntimeError):
    """工作区登记或访问边界操作失败。"""


class WorkspaceRegistrationError(WorkspaceError):
    """工作区根目录不存在、不可访问或不是目录。"""


class WorkspaceNotFoundError(WorkspaceError, LookupError):
    """指定工作区尚未登记或已经注销。"""


class WorkspaceConflictError(WorkspaceError):
    """工作区根目录或名称与已登记工作区冲突。"""


class WorkspacePathError(WorkspaceError, ValueError):
    """候选路径不符合工作区访问边界。"""


class WorkspaceRootUnavailableError(WorkspacePathError):
    """工作区根目录在登记后消失或被替换。"""


class WorkspaceFileNotFoundError(WorkspaceError, FileNotFoundError):
    """工作区内指定文件或目录组件不存在。"""


class WorkspaceSecureOpenUnavailableError(WorkspaceError):
    """当前平台不具备安全目录文件描述符打开能力。"""


class Workspace(ImmutableModel):
    """一个由用户明确授权的本地目录。"""

    workspace_id: UUID = Field(default_factory=uuid4, description="工作区唯一标识")
    name: str = Field(min_length=1, max_length=128, description="工作区显示名称")
    root_path: Path = Field(description="规范化后的绝对工作区根路径")
    root_device: int = Field(ge=0, strict=True, description="登记时根目录所在设备标识")
    root_inode: int = Field(ge=0, strict=True, description="登记时根目录 inode 标识")
    registered_at: datetime = Field(
        default_factory=lambda: datetime.now(UTC),
        description="工作区登记时间",
    )

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str) -> str:
        """拒绝空白名称和控制字符，避免 UI 与日志中的歧义。"""
        if value != value.strip() or not value:
            raise ValueError("工作区名称不能为空或包含首尾空白")
        if any(ord(character) < 32 or ord(character) == 127 for character in value):
            raise ValueError("工作区名称不能包含控制字符")
        return value

    @field_validator("root_path")
    @classmethod
    def normalize_root_path(cls, value: Path) -> Path:
        """检查绝对路径并保留注册表已规范化的路径文本。"""
        path = Path(value).expanduser()
        if not path.is_absolute():
            raise ValueError("工作区根路径必须是绝对路径")
        # WorkspaceRegistry.register 会在模型创建前规范化路径。模型恢复时必须
        # 保留数据库中的原始规范路径，不能再次跟随可能已被替换的符号链接。
        return path

    @field_validator("registered_at")
    @classmethod
    def normalize_registered_at(cls, value: datetime) -> datetime:
        return normalize_utc_timestamp(value, "registered_at")


class WorkspacePathResolver:
    """把相对路径解析到已登记根目录内，并检查符号链接的最终目标。

    该解析器只负责路径边界决策，不负责打开文件。检查与使用之间仍存在
    TOCTOU 竞争窗口；真正的文件工具必须进一步使用目录文件描述符及
    O_NOFOLLOW / openat 等受限打开方式。
    """

    def resolve(self, workspace: Workspace, relative_path: str | PathLike[str]) -> Path:
        """解析工作区内路径；允许目标尚不存在，但拒绝任何越界结果。"""
        if not isinstance(workspace, Workspace):
            raise TypeError("workspace 必须是 Workspace 实例")

        root = self._resolve_root(workspace)
        parts = self.relative_parts(relative_path)
        try:
            candidate = root.joinpath(*parts).resolve(strict=False)
        except (OSError, RuntimeError) as error:
            raise WorkspacePathError("候选路径无法安全解析") from error

        try:
            candidate.relative_to(root)
        except ValueError as error:
            raise WorkspacePathError("解析后的路径超出授权工作区") from error
        return candidate

    @staticmethod
    def relative_parts(relative_path: str | PathLike[str]) -> tuple[str, ...]:
        """校验并拆分可移植相对路径，供需要自行安全打开的工具复用。"""
        raw_path = WorkspacePathResolver._path_text(relative_path)
        if not raw_path or not raw_path.strip():
            raise WorkspacePathError("工作区相对路径不能为空")
        if "\x00" in raw_path:
            raise WorkspacePathError("路径不能包含 NUL 字符")

        # 同时识别 POSIX 和 Windows 绝对路径，避免跨平台路径被误判为普通文件名。
        windows_path = PureWindowsPath(raw_path)
        if windows_path.drive or windows_path.root:
            raise WorkspacePathError("只能访问工作区内的相对路径")

        # 统一分隔符后再检查，避免在 POSIX 主机上把反斜杠形式的 .. 当作普通字符。
        portable_path = PurePosixPath(raw_path.replace("\\", "/"))
        if portable_path.is_absolute():
            raise WorkspacePathError("只能访问工作区内的相对路径")
        if any(part == ".." for part in portable_path.parts):
            raise WorkspacePathError("路径不能包含 ..")
        if any(":" in part for part in portable_path.parts):
            # Windows Alternate Data Stream 使用冒号，不作为可移植工作区路径接受。
            raise WorkspacePathError("路径组件不能包含冒号")
        return portable_path.parts

    @staticmethod
    def _path_text(value: str | PathLike[str]) -> str:
        """接受字符串或 PathLike，并拒绝 bytes 等有歧义的路径输入。"""
        try:
            path_text = fspath(value)
        except TypeError as error:
            raise TypeError("relative_path 必须是字符串或 PathLike") from error
        if not isinstance(path_text, str):
            raise TypeError("relative_path 必须是文本路径")
        return path_text

    @staticmethod
    def _resolve_root(workspace: Workspace) -> Path:
        """确认根目录仍是登记时的规范目录，而不是后来替换的符号链接。"""
        try:
            root = workspace.root_path.resolve(strict=True)
        except (OSError, RuntimeError) as error:
            raise WorkspaceRootUnavailableError("工作区根目录已不可访问") from error
        if root != workspace.root_path or not root.is_dir():
            raise WorkspaceRootUnavailableError("工作区根目录已改变或不再是目录")
        metadata = root.stat()
        if (
            metadata.st_dev != workspace.root_device
            or metadata.st_ino != workspace.root_inode
        ):
            raise WorkspaceRootUnavailableError("工作区根目录已被替换")
        return root


class WorkspaceRegistry:
    """进程内工作区登记表；可选按认证主体将登记持久化到 SQLite。

    启用持久化时，runtime_store 和 owner_id 必须同时提供。owner_id 必须来自
    宿主的可信身份解析器，不能直接采用模型工具参数或未经验证的请求字段。
    每个安全主体应持有独立 Registry；若共享实例，宿主仍须逐次授权 workspace_id。
    """

    def __init__(
        self,
        *,
        path_resolver: WorkspacePathResolver | None = None,
        clock: Callable[[], datetime] | None = None,
        runtime_store: SQLiteRuntimeStore | None = None,
        owner_id: str | None = None,
    ) -> None:
        if path_resolver is not None and not isinstance(path_resolver, WorkspacePathResolver):
            raise TypeError("path_resolver 必须是 WorkspacePathResolver 实例")
        if clock is not None and not callable(clock):
            raise TypeError("clock 必须可调用")
        if runtime_store is not None and not isinstance(runtime_store, SQLiteRuntimeStore):
            raise TypeError("runtime_store 必须是 SQLiteRuntimeStore 或 None")
        if (runtime_store is None) != (owner_id is None):
            raise ValueError("runtime_store 和 owner_id 必须同时提供或同时省略")
        if owner_id is not None:
            if not isinstance(owner_id, str) or len(owner_id) > 128:
                raise ValueError("owner_id 必须是 1 到 128 个字符的文本")
            validate_trimmed_name(owner_id, "owner_id")
            if any(ord(character) < 32 or ord(character) == 127 for character in owner_id):
                raise ValueError("owner_id 不能包含控制字符")

        self._path_resolver = path_resolver or WorkspacePathResolver()
        self._clock = clock or (lambda: datetime.now(UTC))
        self._runtime_store = runtime_store
        self._owner_id = owner_id
        self._lock = RLock()
        self._by_id: dict[UUID, Workspace] = {}
        self._by_name: dict[str, UUID] = {}
        self._by_root: dict[Path, UUID] = {}

        # 只加载当前主体仍有效的登记；其他主体的根路径不会进入此 Registry。
        self._refresh_persistent_registrations()

    @staticmethod
    def _workspace_from_record(record: WorkspaceRegistrationRecord) -> Workspace:
        """从持久化身份恢复工作区，保留原始根路径以检测符号链接替换。"""
        return Workspace(
            workspace_id=record.workspace_id,
            name=record.name,
            root_path=Path(record.root_path),
            root_device=record.root_device,
            root_inode=record.root_inode,
            registered_at=record.registered_at,
        )

    def _cache_workspace(self, workspace: Workspace) -> None:
        """将主体已验证的工作区快照写入当前进程的登记索引。"""
        name_key = workspace.name.casefold()
        existing_name = self._by_name.get(name_key)
        existing_root = self._by_root.get(workspace.root_path)
        if (
            (existing_name is not None and existing_name != workspace.workspace_id)
            or (existing_root is not None and existing_root != workspace.workspace_id)
        ):
            raise WorkspaceConflictError("持久化工作区登记包含重复名称或根路径")
        self._by_id[workspace.workspace_id] = workspace
        self._by_name[name_key] = workspace.workspace_id
        self._by_root[workspace.root_path] = workspace.workspace_id

    def _remove_workspace(self, workspace_id: UUID) -> None:
        """从进程内索引移除已注销或不再属于当前主体的登记。"""
        workspace = self._by_id.pop(workspace_id, None)
        if workspace is not None:
            self._by_name.pop(workspace.name.casefold(), None)
            self._by_root.pop(workspace.root_path, None)

    def _refresh_persistent_registrations(self) -> None:
        """同步当前主体的活动登记，支持同一主体的其他进程注册/注销。"""
        if self._runtime_store is None or self._owner_id is None:
            return
        with self._lock:
            records = self._runtime_store.list_workspace_registrations(self._owner_id)
            active_ids = {record.workspace_id for record in records}
            for workspace_id in tuple(self._by_id):
                if workspace_id not in active_ids:
                    self._remove_workspace(workspace_id)
            for record in records:
                workspace = self._workspace_from_record(record)
                existing = self._by_id.get(workspace.workspace_id)
                if existing is None:
                    self._cache_workspace(workspace)
                    continue
                if (
                    existing.name != workspace.name
                    or existing.root_path != workspace.root_path
                    or existing.root_device != workspace.root_device
                    or existing.root_inode != workspace.root_inode
                ):
                    raise WorkspaceConflictError("内存工作区与持久化登记身份不一致")

    @property
    def owner_id(self) -> str | None:
        """返回此登记表所属的可信安全主体；纯内存模式为空。"""
        return self._owner_id

    @property
    def runtime_store(self) -> SQLiteRuntimeStore | None:
        """返回持久化登记所使用的仓储，供宿主验证运行时依赖是否一致。"""
        return self._runtime_store

    @property
    def is_persistent(self) -> bool:
        """指示登记表是否会在 SQLite 重启后恢复。"""
        return self._runtime_store is not None

    def register(
        self,
        root_path: str | PathLike[str],
        *,
        name: str | None = None,
    ) -> Workspace:
        """登记一个已存在的目录；重复根路径和名称都会被拒绝。"""
        # 先清理其他进程已经注销的缓存，避免旧索引阻止合法的重新登记。
        self._refresh_persistent_registrations()
        try:
            raw_path = fspath(root_path)
        except TypeError as error:
            raise TypeError("root_path 必须是字符串或 PathLike") from error
        if not isinstance(raw_path, str) or not raw_path.strip():
            raise TypeError("root_path 必须是非空文本路径")

        try:
            canonical_root = Path(raw_path).expanduser().resolve(strict=True)
        except (OSError, RuntimeError) as error:
            raise WorkspaceRegistrationError("工作区根目录不存在或无法解析") from error
        if not canonical_root.is_dir():
            raise WorkspaceRegistrationError("工作区根路径必须指向目录")

        workspace_name = name if name is not None else (canonical_root.name or "workspace")
        try:
            root_metadata = canonical_root.stat()
        except OSError as error:
            raise WorkspaceRegistrationError("无法读取工作区根目录元数据") from error
        workspace = Workspace(
            name=workspace_name,
            root_path=canonical_root,
            root_device=root_metadata.st_dev,
            root_inode=root_metadata.st_ino,
            registered_at=self._clock(),
        )
        name_key = workspace.name.casefold()

        with self._lock:
            if canonical_root in self._by_root:
                raise WorkspaceConflictError("该工作区根目录已经登记")
            if name_key in self._by_name:
                raise WorkspaceConflictError("工作区名称已经被使用")
            if self._runtime_store is not None and self._owner_id is not None:
                record = WorkspaceRegistrationRecord(
                    workspace_id=workspace.workspace_id,
                    owner_id=self._owner_id,
                    name=workspace.name,
                    root_path=str(workspace.root_path),
                    root_device=workspace.root_device,
                    root_inode=workspace.root_inode,
                    registered_at=workspace.registered_at,
                )
                try:
                    self._runtime_store.register_workspace_registration(record)
                except WorkspaceRegistrationConflictError as error:
                    raise WorkspaceConflictError(
                        "该主体已登记相同名称或根目录的工作区"
                    ) from error
            self._by_id[workspace.workspace_id] = workspace
            self._by_name[name_key] = workspace.workspace_id
            self._by_root[canonical_root] = workspace.workspace_id
        return workspace

    def get(self, workspace_id: UUID) -> Workspace:
        """按唯一标识读取已登记工作区。"""
        if not isinstance(workspace_id, UUID):
            raise TypeError("workspace_id 必须是 UUID")
        with self._lock:
            workspace = self._by_id.get(workspace_id)
            if self._runtime_store is not None and self._owner_id is not None:
                stored = self._runtime_store.get_workspace_registration(
                    self._owner_id,
                    workspace_id,
                )
                if stored is None:
                    self._remove_workspace(workspace_id)
                    raise WorkspaceNotFoundError(
                        f"workspace_id={workspace_id} 不再属于当前主体或已经注销"
                    )
                if workspace is None:
                    workspace = self._workspace_from_record(stored)
                    self._cache_workspace(workspace)
                elif (
                    stored.name != workspace.name
                    or stored.root_path != str(workspace.root_path)
                    or stored.root_device != workspace.root_device
                    or stored.root_inode != workspace.root_inode
                ):
                    raise WorkspaceConflictError("内存工作区与持久化登记身份不一致")
            if workspace is None:
                raise WorkspaceNotFoundError(f"workspace_id={workspace_id} 不存在")
            return workspace

    @contextmanager
    def access(self, workspace_id: UUID) -> Iterator[Workspace]:
        """在短时访问期间固定工作区登记，避免并发注销打断文件操作。"""
        if not isinstance(workspace_id, UUID):
            raise TypeError("workspace_id 必须是 UUID")
        with self._lock:
            # 持久化模式会在 get() 中重新确认 owner_id 和活动状态，确保
            # 其他进程注销后，旧 Registry 不能继续访问已撤销的目录。
            workspace = self.get(workspace_id)
            if self._runtime_store is not None:
                # 多文件补丁可能在进程中断后留下逐文件发布的中间状态。
                # 在任何文件工具获得访问权之前，先用 SQLite 恢复日志完成事务。
                from forge.workspaces.patching import (
                    recover_pending_workspace_patch_transaction,
                )

                recover_pending_workspace_patch_transaction(self, workspace)
            yield workspace

    def list(self) -> tuple[Workspace, ...]:
        """返回稳定排序的工作区快照；持久化模式先同步主体活动登记。"""
        self._refresh_persistent_registrations()
        with self._lock:
            workspaces = tuple(self._by_id.values())
        return tuple(
            sorted(workspaces, key=lambda item: (item.name.casefold(), str(item.workspace_id)))
        )

    def unregister(self, workspace_id: UUID) -> Workspace:
        """从登记表移除工作区，不删除也不修改其目录内容。"""
        if not isinstance(workspace_id, UUID):
            raise TypeError("workspace_id 必须是 UUID")
        # 先恢复可能中断的补丁事务；仓储还会在注销事务中再次检查活动日志。
        with self.access(workspace_id):
            pass
        # get() 会在持久化模式下加载其他进程新登记的工作区并校验归属。
        workspace = self.get(workspace_id)
        with self._lock:
            if self._runtime_store is not None and self._owner_id is not None:
                removed = self._runtime_store.unregister_workspace_registration(
                    self._owner_id,
                    workspace_id,
                    at=self._clock(),
                )
                if not removed:
                    self._remove_workspace(workspace_id)
                    raise WorkspaceNotFoundError(
                        f"workspace_id={workspace_id} 不再属于当前主体或已经注销"
                    )
            self._remove_workspace(workspace_id)
        return workspace

    def resolve_path(
        self,
        workspace_id: UUID,
        relative_path: str | PathLike[str],
    ) -> Path:
        """在指定工作区的授权根目录内解析相对路径。"""
        with self._lock:
            workspace = self.get(workspace_id)
            return self._path_resolver.resolve(workspace, relative_path)
