"""受宿主身份认证与运行访问策略保护的审批 API。"""

from collections.abc import Awaitable, Callable
from datetime import datetime
from inspect import isawaitable
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request
from pydantic import Field

from forge.base import ImmutableModel
from forge.persistence import (
    RunConflictError,
    RunNotFoundError,
    SQLiteRuntimeStore,
    ToolApprovalConflictError,
    ToolApprovalStatus,
)
from forge.runtime import AgentRuntime
from forge.validation import validate_trimmed_name

# 认证器必须从可信凭据解析主体；不得从审批请求体读取 reviewer_id。
PrincipalResolver = Callable[[Request], str | Awaitable[str]]
# 访问策略可根据主体、运行记录和工作区归属判断是否允许查看/审批。
RunAccessAuthorizer = Callable[
    [str, UUID, SQLiteRuntimeStore],
    bool | Awaitable[bool],
]
# AgentRuntime 由宿主按主体和运行上下文提供，API 不自行构造模型或工具执行环境。
AgentRuntimeProvider = Callable[
    [str, UUID],
    AgentRuntime | Awaitable[AgentRuntime],
]


class ApprovalSummary(ImmutableModel):
    """可供审批界面展示的最小审批记录，不暴露原始工具参数。"""

    approval_id: UUID = Field(description="审批请求唯一标识")
    tool_call_id: UUID = Field(description="原始工具调用唯一标识")
    tool_name: str = Field(description="工具注册名称")
    workspace_id: UUID | None = Field(default=None, description="关联工作区")
    policy_id: UUID = Field(description="创建审批请求时的策略快照")
    policy_version: int = Field(description="创建审批请求时的策略版本")
    status: ToolApprovalStatus = Field(description="审批状态")
    created_at: datetime = Field(description="审批请求创建时间")
    resolved_at: datetime | None = Field(default=None, description="审批决策时间")
    consumed_at: datetime | None = Field(default=None, description="批准凭据消费时间")


class ApprovalListResponse(ImmutableModel):
    """某次运行的审批请求与决策列表。"""

    run_id: UUID = Field(description="运行任务标识")
    approvals: tuple[ApprovalSummary, ...] = Field(description="按持久化创建顺序排列的审批记录")


class ApprovalDecisionRequest(ImmutableModel):
    """用户对一次审批请求作出的决定。"""

    approved: bool = Field(description="true 表示批准，false 表示拒绝")


class ApprovalDecisionResponse(ImmutableModel):
    """审批决策及恢复执行后的运行状态摘要。"""

    run_id: UUID = Field(description="运行任务标识")
    status: str = Field(description="决策处理后的运行状态")
    revision: int = Field(ge=0, description="最新运行状态版本")
    pending_approval_count: int = Field(ge=0, description="尚未处理的审批数量")
    tool_result_count: int = Field(ge=0, description="已持久化的工具结果数量")


async def _maybe_await[T](value: T | Awaitable[T]) -> T:
    """同时支持同步和异步的宿主认证/授权回调。"""
    if isawaitable(value):
        return await value
    return value


def create_approval_router(
    *,
    principal_resolver: PrincipalResolver | None,
    run_authorizer: RunAccessAuthorizer | None,
    runtime_provider: AgentRuntimeProvider | None,
) -> APIRouter:
    """创建默认 fail closed 的审批路由；身份认证与资源授权由宿主注入。"""
    router = APIRouter(tags=["approvals"])

    async def authorize_run(request: Request, run_id: UUID) -> tuple[str, SQLiteRuntimeStore]:
        if principal_resolver is None or run_authorizer is None:
            raise HTTPException(
                status_code=503,
                detail="审批 API 尚未配置身份认证和运行访问策略",
            )
        principal = await _maybe_await(principal_resolver(request))
        if (
            not isinstance(principal, str)
            or not principal
            or len(principal) > 128
            or principal != principal.strip()
        ):
            raise HTTPException(status_code=401, detail="身份认证失败")

        store = getattr(request.app.state, "runtime_store", None)
        if not callable(getattr(store, "list_tool_approvals", None)):
            raise HTTPException(status_code=503, detail="运行仓储尚未就绪")
        allowed = await _maybe_await(run_authorizer(principal, run_id, store))
        if allowed is not True:
            # 不区分不存在和无权访问，避免通过审批 API 枚举其他用户的运行。
            raise HTTPException(status_code=404, detail="运行任务不存在")
        return validate_trimmed_name(principal, "principal_id"), store

    @router.get(
        "/runs/{run_id}/approvals",
        response_model=ApprovalListResponse,
    )
    async def list_approvals(run_id: UUID, request: Request) -> ApprovalListResponse:
        """列出当前主体有权访问的运行审批记录。"""
        _, store = await authorize_run(request, run_id)
        try:
            approvals = store.list_tool_approvals(run_id)
        except RunNotFoundError as error:
            raise HTTPException(status_code=404, detail="运行任务不存在") from error
        return ApprovalListResponse(
            run_id=run_id,
            approvals=tuple(
                ApprovalSummary(
                    approval_id=item.approval_id,
                    tool_call_id=item.binding.tool_call_id,
                    tool_name=item.binding.tool_name,
                    workspace_id=item.binding.workspace_id,
                    policy_id=item.binding.policy_id,
                    policy_version=item.binding.policy_version,
                    status=item.status,
                    created_at=item.created_at,
                    resolved_at=item.resolved_at,
                    consumed_at=item.consumed_at,
                )
                for item in approvals
            ),
        )

    @router.post(
        "/runs/{run_id}/approvals/{approval_id}",
        response_model=ApprovalDecisionResponse,
    )
    async def decide_approval(
        run_id: UUID,
        approval_id: UUID,
        payload: ApprovalDecisionRequest,
        request: Request,
    ) -> ApprovalDecisionResponse:
        """从认证主体取得 reviewer_id，持久化决定并按需恢复原工具批次。"""
        principal, _ = await authorize_run(request, run_id)
        if runtime_provider is None:
            raise HTTPException(status_code=503, detail="AgentRuntime 尚未接入 API 宿主")
        runtime = await _maybe_await(runtime_provider(principal, run_id))
        if not callable(getattr(runtime, "resolve_tool_approval", None)):
            raise HTTPException(status_code=503, detail="运行时审批服务不可用")
        try:
            result = await runtime.resolve_tool_approval(
                run_id,
                approval_id,
                approved=payload.approved,
                reviewer_id=principal,
            )
        except RunNotFoundError as error:
            raise HTTPException(status_code=404, detail="运行任务或审批请求不存在") from error
        except (RunConflictError, ToolApprovalConflictError) as error:
            raise HTTPException(
                status_code=409,
                detail="审批请求已处理或运行状态已变化，请刷新后重试",
            ) from error
        state = result.state
        return ApprovalDecisionResponse(
            run_id=state.run_id,
            status=state.status.value,
            revision=state.revision,
            pending_approval_count=len(state.pending_approvals),
            tool_result_count=state.tool_result_count,
        )

    return router
