"""将工作区服务、工具处理函数与持久化审查账本组合为一个运行时工具集。"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from forge.persistence import SQLiteRuntimeStore
from forge.runtime.stop_controller import StopController
from forge.security.permissions import PermissionEngine
from forge.tools.dispatcher import ToolAuthorizer, ToolDispatcher, ToolHandler
from forge.tools.registry import ToolDefinition, ToolRegistry
from forge.workspaces.file_access import (
    WorkspaceCodeSearcher,
    WorkspaceFileReader,
    WorkspaceFileWriter,
)
from forge.workspaces.git_access import WorkspaceGitInspector
from forge.workspaces.patching import WorkspacePatchApplier
from forge.workspaces.registry import WorkspaceRegistry
from forge.workspaces.review import WorkspaceChangeReviewer
from forge.workspaces.tools import (
    WORKSPACE_APPLY_PATCH_DEFINITION,
    WORKSPACE_GIT_DIFF_DEFINITION,
    WORKSPACE_GIT_LOG_DEFINITION,
    WORKSPACE_GIT_STATUS_DEFINITION,
    WORKSPACE_READ_FILE_DEFINITION,
    WORKSPACE_REVIEW_CHANGES_DEFINITION,
    WORKSPACE_SEARCH_DEFINITION,
    WORKSPACE_VERIFY_CHANGES_DEFINITION,
    WORKSPACE_WRITE_FILE_DEFINITION,
    create_workspace_git_handlers,
    create_workspace_patch_handlers,
    create_workspace_read_handlers,
    create_workspace_review_ledger_handlers,
    create_workspace_search_handlers,
    create_workspace_write_handlers,
)

if TYPE_CHECKING:
    from forge.execution.docker import ExecutionBackend
    from forge.runtime.agent_runtime import AgentRuntime
    from forge.runtime.model_adapter import ModelAdapter


_WORKSPACE_TOOL_DEFINITIONS = (
    WORKSPACE_READ_FILE_DEFINITION,
    WORKSPACE_SEARCH_DEFINITION,
    WORKSPACE_WRITE_FILE_DEFINITION,
    WORKSPACE_APPLY_PATCH_DEFINITION,
    WORKSPACE_GIT_STATUS_DEFINITION,
    WORKSPACE_GIT_DIFF_DEFINITION,
    WORKSPACE_GIT_LOG_DEFINITION,
    WORKSPACE_REVIEW_CHANGES_DEFINITION,
    WORKSPACE_VERIFY_CHANGES_DEFINITION,
)


class WorkspaceToolset:
    """为一个受信任的工作区登记域装配完整的 AgentRuntime 工具集。

    文件读写、搜索、补丁、Git 检查和持久化变更审查共享同一个
    WorkspaceRegistry。审查处理函数始终绑定调用方提供的 SQLiteRuntimeStore，
    不会退回只存在于进程内的临时审查结果。

    WorkspaceRegistry 必须按用户/安全主体隔离。若宿主选择在多个主体之间
    共享登记表，必须通过 authorizer 额外验证每次调用对 workspace_id 的访问权。
    工具集不会自动登记目录，也不会自动授予任何工具权限；没有显式授权时，
    ToolDispatcher 默认拒绝执行。
    """

    def __init__(
        self,
        workspace_registry: WorkspaceRegistry,
        runtime_store: SQLiteRuntimeStore,
        *,
        permission_engine: PermissionEngine | None = None,
        authorizer: ToolAuthorizer | None = None,
        stop_controller: StopController | None = None,
        tool_timeout_seconds: float = 30.0,
        execution_backend: ExecutionBackend | None = None,
    ) -> None:
        if not isinstance(workspace_registry, WorkspaceRegistry):
            raise TypeError("workspace_registry 必须是 WorkspaceRegistry 实例")
        if not isinstance(runtime_store, SQLiteRuntimeStore):
            raise TypeError("runtime_store 必须是 SQLiteRuntimeStore 实例")
        if permission_engine is not None and not isinstance(
            permission_engine,
            PermissionEngine,
        ):
            raise TypeError("permission_engine 必须是 PermissionEngine 或 None")
        if authorizer is not None and not callable(authorizer):
            raise TypeError("authorizer 必须可调用或 None")
        if stop_controller is not None and not isinstance(stop_controller, StopController):
            raise TypeError("stop_controller 必须是 StopController 或 None")

        self._workspace_registry = workspace_registry
        self._runtime_store = runtime_store

        # 每个服务都使用同一登记表，确保文件操作和审查共享路径边界与访问锁。
        self._file_reader = WorkspaceFileReader(workspace_registry)
        self._code_searcher = WorkspaceCodeSearcher(workspace_registry)
        self._file_writer = WorkspaceFileWriter(workspace_registry)
        self._patch_applier = WorkspacePatchApplier(workspace_registry)
        self._git_inspector = WorkspaceGitInspector(workspace_registry)
        self._change_reviewer = WorkspaceChangeReviewer(
            workspace_registry,
            self._git_inspector,
        )

        self._tool_registry = ToolRegistry(_WORKSPACE_TOOL_DEFINITIONS)
        handlers: dict[str, ToolHandler] = {}
        for handler_group in (
            create_workspace_read_handlers(self._file_reader),
            create_workspace_search_handlers(self._code_searcher),
            create_workspace_write_handlers(self._file_writer),
            create_workspace_patch_handlers(self._patch_applier),
            create_workspace_git_handlers(self._git_inspector),
        ):
            duplicate_names = handlers.keys() & handler_group.keys()
            if duplicate_names:
                names = ", ".join(sorted(duplicate_names))
                raise ValueError(f"工作区工具处理函数存在重复名称：{names}")
            handlers.update(handler_group)

        if execution_backend is not None:
            from forge.execution.workspace import SANDBOX, check_handler

            self._tool_registry.register(SANDBOX)
            handlers[SANDBOX.name] = check_handler(workspace_registry, execution_backend)

        contextual_handlers = create_workspace_review_ledger_handlers(
            self._change_reviewer,
            runtime_store,
        )
        duplicate_names = handlers.keys() & contextual_handlers.keys()
        if duplicate_names:
            names = ", ".join(sorted(duplicate_names))
            raise ValueError(f"工作区上下文处理函数存在重复名称：{names}")

        self._dispatcher = ToolDispatcher(
            self._tool_registry,
            handlers,
            contextual_handlers=contextual_handlers,
            authorizer=authorizer,
            permission_engine=permission_engine,
            stop_controller=stop_controller,
            tool_timeout_seconds=tool_timeout_seconds,
        )

    @property
    def workspace_registry(self) -> WorkspaceRegistry:
        """返回由宿主拥有、用于登记已授权目录的工作区注册表。"""
        return self._workspace_registry

    @property
    def runtime_store(self) -> SQLiteRuntimeStore:
        """返回与审查账本共享的运行仓储。"""
        return self._runtime_store

    @property
    def tool_registry(self) -> ToolRegistry:
        """返回工具定义注册表；应在创建 AgentRuntime 后保持其结构稳定。"""
        return self._tool_registry

    @property
    def dispatcher(self) -> ToolDispatcher:
        """返回已装配全部工作区处理函数的统一调度器。"""
        return self._dispatcher

    @property
    def definitions(self) -> tuple[ToolDefinition, ...]:
        """返回模型可见的不可变工作区工具定义快照。"""
        return self._tool_registry.list_tools()

    def create_agent_runtime(
        self,
        model_adapter: ModelAdapter,
        **runtime_options: Any,
    ) -> AgentRuntime:
        """创建共享同一调度器和 SQLite 仓储的 AgentRuntime。

        runtime_store 由工具集固定提供，避免 AgentRuntime 写入一个数据库而
        审查账本写入另一个数据库。其他 Worker、时钟和租约选项仍由宿主传入。
        """
        from forge.runtime.agent_runtime import AgentRuntime

        supplied_store = runtime_options.pop("runtime_store", self._runtime_store)
        if supplied_store is not self._runtime_store:
            raise ValueError("AgentRuntime 必须与 WorkspaceToolset 使用同一个 runtime_store")
        return AgentRuntime(
            model_adapter,
            self._dispatcher,
            runtime_store=self._runtime_store,
            **runtime_options,
        )
