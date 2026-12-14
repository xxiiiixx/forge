"""受宿主认证、目录授权和主体隔离保护的工作区管理 API。"""

from collections.abc import Awaitable, Callable
from datetime import datetime
from inspect import isawaitable
from pathlib import Path
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request, status
from pydantic import Field, ValidationError, field_validator

from forge.api.approvals import PrincipalResolver
from forge.base import ImmutableModel
from forge.persistence import SQLiteRuntimeStore
from forge.workspaces import (
    Workspace,
    WorkspaceConflictError,
    WorkspaceNotFoundError,
    WorkspaceRegistrationError,
    WorkspaceRegistry,
)

# Registry 必须由宿主按认证主体创建，且绑定应用 lifespan 管理的同一个仓储。
WorkspaceRegistryProvider = Callable[
    [str, SQLiteRuntimeStore],
    WorkspaceRegistry | Awaitable[WorkspaceRegistry],
]
# 宿主可限制允许登记的根目录，例如仅允许用户选择的项目目录。
WorkspaceRegistrationAuthorizer = Callable[
    [str, Path],
    bool | Awaitable[bool],
]
# 列表和注销操作都通过宿主策略再次确认工作区访问权。
WorkspaceAccessAuthorizer = Callable[
    [str, Workspace, SQLiteRuntimeStore],
    bool | Awaitable[bool],
]


class WorkspaceRegistrationRequest(ImmutableModel):
    """用户明确提交的本地工作区目录。"""

    root_path: str = Field(
        min_length=1,
        max_length=4096,
        description="服务器本地的绝对目录路径",
    )
    name: str | None = Field(
        default=None,
        min_length=1,
        max_length=128,
        description="可选工作区显示名称",
    )

    @field_validator("root_path")
    @classmethod
    def validate_root_path(cls, value: str) -> str:
        """拒绝 NUL 和控制字符；不擅自裁剪合法文件名中的空格。"""
        if not value.strip() or any(
            ord(character) < 32 or ord(character) == 127 for character in value
        ):
            raise ValueError("root_path 不能为空或包含控制字符")
        try:
            expanded_path = Path(value).expanduser()
        except (OSError, RuntimeError) as error:
            raise ValueError("root_path 无法展开为本地路径") from error
        if not expanded_path.is_absolute():
            raise ValueError("root_path 必须是绝对路径")
        return value


class WorkspaceSummary(ImmutableModel):
    """返回给已授权主体的工作区摘要。"""

    workspace_id: UUID = Field(description="工作区唯一标识")
    name: str = Field(description="工作区显示名称")
    root_path: str = Field(description="规范化后的本地根目录")
    registered_at: datetime = Field(description="工作区登记时间")


class WorkspaceListResponse(ImmutableModel):
    """当前主体可访问的工作区列表。"""

    workspaces: tuple[WorkspaceSummary, ...] = Field(description="按名称稳定排序")


class WorkspaceUnregistrationResponse(ImmutableModel):
    """工作区软注销结果；底层登记历史仍保留。"""

    workspace_id: UUID = Field(description="已注销的工作区唯一标识")
    unregistered: bool = Field(default=True, description="是否已注销")


async def _maybe_await[T](value: T | Awaitable[T]) -> T:
    """同时支持同步和异步的宿主认证、授权及 Registry 提供器。"""
    if isawaitable(value):
        return await value
    return value


def _summary(workspace: Workspace) -> WorkspaceSummary:
    """只暴露工作区管理所需字段，不返回设备号或 inode。"""
    return WorkspaceSummary(
        workspace_id=workspace.workspace_id,
        name=workspace.name,
        root_path=str(workspace.root_path),
        registered_at=workspace.registered_at,
    )


def create_workspace_router(
    *,
    principal_resolver: PrincipalResolver | None,
    registry_provider: WorkspaceRegistryProvider | None,
    registration_authorizer: WorkspaceRegistrationAuthorizer | None,
    access_authorizer: WorkspaceAccessAuthorizer | None,
) -> APIRouter:
    """创建默认 fail closed 的工作区管理路由。"""
    for name, callback in (
        ("principal_resolver", principal_resolver),
        ("registry_provider", registry_provider),
        ("registration_authorizer", registration_authorizer),
        ("access_authorizer", access_authorizer),
    ):
        if callback is not None and not callable(callback):
            raise TypeError(f"{name} 必须可调用或 None")

    router = APIRouter(tags=["workspaces"])

    async def resolve_registry(
        request: Request,
    ) -> tuple[str, SQLiteRuntimeStore, WorkspaceRegistry]:
        if principal_resolver is None or registry_provider is None:
            raise HTTPException(
                status_code=503,
                detail="工作区 API 尚未配置身份认证和 Registry 提供器",
            )

        principal = await _maybe_await(principal_resolver(request))
        if (
            not isinstance(principal, str)
            or not principal
            or len(principal) > 128
            or principal != principal.strip()
            or any(ord(character) < 32 or ord(character) == 127 for character in principal)
        ):
            raise HTTPException(status_code=401, detail="身份认证失败")

        store = getattr(request.app.state, "runtime_store", None)
        if not isinstance(store, SQLiteRuntimeStore):
            raise HTTPException(status_code=503, detail="运行仓储尚未就绪")

        registry = await _maybe_await(registry_provider(principal, store))
        if (
            not isinstance(registry, WorkspaceRegistry)
            or not registry.is_persistent
            or registry.owner_id != principal
            or registry.runtime_store is not store
        ):
            raise HTTPException(
                status_code=503,
                detail="宿主必须提供绑定当前主体和应用仓储的持久化 Registry",
            )
        return principal, store, registry

    @router.get("/workspaces", response_model=WorkspaceListResponse)
    async def list_workspaces(request: Request) -> WorkspaceListResponse:
        """列出当前认证主体经宿主访问策略允许查看的工作区。"""
        if access_authorizer is None:
            raise HTTPException(status_code=503, detail="工作区访问策略尚未配置")
        principal, store, registry = await resolve_registry(request)
        visible: list[WorkspaceSummary] = []
        for workspace in registry.list():
            allowed = await _maybe_await(
                access_authorizer(principal, workspace, store)
            )
            if allowed is True:
                visible.append(_summary(workspace))
        return WorkspaceListResponse(workspaces=tuple(visible))

    @router.post(
        "/workspaces",
        response_model=WorkspaceSummary,
        status_code=status.HTTP_201_CREATED,
    )
    async def register_workspace(
        payload: WorkspaceRegistrationRequest,
        request: Request,
    ) -> WorkspaceSummary:
        """先由宿主授权规范化路径，再将工作区登记到当前主体名下。"""
        if registration_authorizer is None:
            raise HTTPException(status_code=503, detail="工作区登记策略尚未配置")
        principal, _, registry = await resolve_registry(request)

        try:
            root_path = Path(payload.root_path).expanduser().resolve(strict=True)
            root_metadata = root_path.stat()
        except (OSError, RuntimeError, ValueError) as error:
            raise HTTPException(
                status_code=422,
                detail="工作区目录不存在或无法解析",
            ) from error
        if not root_path.is_dir():
            raise HTTPException(status_code=422, detail="工作区根路径必须是目录")

        allowed = await _maybe_await(registration_authorizer(principal, root_path))
        if allowed is not True:
            raise HTTPException(status_code=403, detail="宿主策略不允许登记此目录")

        try:
            workspace = registry.register(root_path, name=payload.name)
        except WorkspaceConflictError as error:
            raise HTTPException(status_code=409, detail="工作区名称或目录已经登记") from error
        except (WorkspaceRegistrationError, ValidationError) as error:
            raise HTTPException(status_code=422, detail="工作区登记参数无效") from error

        # 授权与登记之间若目录被替换，立即软注销新记录，避免授权检查和实际
        # 登记针对不同的文件系统对象。
        if (
            workspace.root_path != root_path
            or workspace.root_device != root_metadata.st_dev
            or workspace.root_inode != root_metadata.st_ino
        ):
            try:
                registry.unregister(workspace.workspace_id)
            except WorkspaceNotFoundError as error:
                raise HTTPException(
                    status_code=503,
                    detail="目录身份发生变化，且无法撤销临时登记",
                ) from error
            raise HTTPException(
                status_code=409,
                detail="授权期间工作区目录发生变化，请重新登记",
            )
        return _summary(workspace)

    @router.delete(
        "/workspaces/{workspace_id}",
        response_model=WorkspaceUnregistrationResponse,
    )
    async def unregister_workspace(
        workspace_id: UUID,
        request: Request,
    ) -> WorkspaceUnregistrationResponse:
        """只允许当前主体注销经宿主访问策略授权的工作区。"""
        if access_authorizer is None:
            raise HTTPException(status_code=503, detail="工作区访问策略尚未配置")
        principal, store, registry = await resolve_registry(request)
        try:
            workspace = registry.get(workspace_id)
        except WorkspaceNotFoundError as error:
            raise HTTPException(status_code=404, detail="工作区不存在") from error

        allowed = await _maybe_await(access_authorizer(principal, workspace, store))
        if allowed is not True:
            raise HTTPException(status_code=404, detail="工作区不存在")

        try:
            registry.unregister(workspace_id)
        except WorkspaceNotFoundError as error:
            raise HTTPException(status_code=404, detail="工作区不存在") from error
        return WorkspaceUnregistrationResponse(workspace_id=workspace_id)

    return router
