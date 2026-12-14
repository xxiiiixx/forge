"""FastAPI 应用工厂与后台 Worker 生命周期管理。"""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Literal

from fastapi import FastAPI
from pydantic import Field

from forge.api.approvals import (
    AgentRuntimeProvider,
    PrincipalResolver,
    RunAccessAuthorizer,
    create_approval_router,
)
from forge.api.workspaces import (
    WorkspaceAccessAuthorizer,
    WorkspaceRegistrationAuthorizer,
    WorkspaceRegistryProvider,
    create_workspace_router,
)
from forge.api.settings import ForgeApiSettings
from forge.base import ImmutableModel
from forge.persistence import SQLiteEventStore, SQLiteRuntimeStore
from forge.runtime import WorkerLeaseReaper


class HealthResponse(ImmutableModel):
    """最小健康检查响应。"""

    status: Literal["ok"] = Field(default="ok", description="应用进程健康状态")


def create_app(
    settings: ForgeApiSettings | None = None,
    *,
    principal_resolver: PrincipalResolver | None = None,
    run_authorizer: RunAccessAuthorizer | None = None,
    runtime_provider: AgentRuntimeProvider | None = None,
    workspace_registry_provider: WorkspaceRegistryProvider | None = None,
    workspace_registration_authorizer: WorkspaceRegistrationAuthorizer | None = None,
    workspace_access_authorizer: WorkspaceAccessAuthorizer | None = None,
) -> FastAPI:
    """创建 Forge API；数据库连接和后台任务只在 lifespan 中启动。

    WorkerLeaseReaper 由应用宿主统一启动和停止。审批路由只有在宿主注入身份解析器、
    运行访问授权器后才允许使用；提交决策还需要注入 AgentRuntime 提供器。工作区路由
    还要求宿主提供主体绑定的持久化 Registry、目录登记授权器和工作区访问授权器。
    所有缺失的安全依赖都会 fail closed。关闭时先停止回收循环，再关闭 EventStore。
    """
    for name, callback in (
        ("principal_resolver", principal_resolver),
        ("run_authorizer", run_authorizer),
        ("runtime_provider", runtime_provider),
        ("workspace_registry_provider", workspace_registry_provider),
        ("workspace_registration_authorizer", workspace_registration_authorizer),
        ("workspace_access_authorizer", workspace_access_authorizer),
    ):
        if callback is not None and not callable(callback):
            raise TypeError(f"{name} 必须可调用或 None")

    config = settings or ForgeApiSettings()
    if not isinstance(config, ForgeApiSettings):
        raise TypeError("settings 必须是 ForgeApiSettings 实例或 None")

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        config.database_path.parent.mkdir(parents=True, exist_ok=True)
        event_store = SQLiteEventStore(config.database_path)
        stop_event = asyncio.Event()
        reaper_task: asyncio.Task[None] | None = None
        try:
            runtime_store = SQLiteRuntimeStore(event_store)
            reaper = WorkerLeaseReaper(
                runtime_store,
                interval_seconds=config.worker_reaper_interval_seconds,
                batch_size=config.worker_reaper_batch_size,
            )
            reaper_task = asyncio.create_task(
                reaper.run(stop_event),
                name="forge-worker-lease-reaper",
            )
            app.state.settings = config
            app.state.event_store = event_store
            app.state.runtime_store = runtime_store
            app.state.worker_lease_reaper = reaper
            app.state.worker_lease_reaper_stop_event = stop_event
            app.state.worker_lease_reaper_task = reaper_task
            yield
        finally:
            stop_event.set()
            try:
                if reaper_task is not None:
                    await reaper_task
            finally:
                event_store.close()

    app = FastAPI(
        title="Forge API",
        version="0.1.0",
        lifespan=lifespan,
    )

    @app.get("/health", response_model=HealthResponse, tags=["health"])
    async def health() -> HealthResponse:
        """报告 API 进程健康状态；不泄露数据库路径或内部配置。"""
        return HealthResponse()

    app.include_router(
        create_approval_router(
            principal_resolver=principal_resolver,
            run_authorizer=run_authorizer,
            runtime_provider=runtime_provider,
        )
    )
    app.include_router(
        create_workspace_router(
            principal_resolver=principal_resolver,
            registry_provider=workspace_registry_provider,
            registration_authorizer=workspace_registration_authorizer,
            access_authorizer=workspace_access_authorizer,
        )
    )
    return app
