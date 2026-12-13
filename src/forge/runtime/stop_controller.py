"""在模型与工具执行边界强制检查运行预算和取消请求。"""

from collections.abc import Callable
from datetime import UTC, datetime
from enum import StrEnum

from forge.models.run_state import RunState, RunStatus
from forge.validation import normalize_utc_timestamp


class StopReason(StrEnum):
    """运行时停止执行的原因类别。"""

    CANCELLED = "cancelled"
    BUDGET_EXHAUSTED = "budget_exhausted"
    TOKEN_USAGE_UNKNOWN = "token_usage_unknown"


class StopRequested(RuntimeError):
    """停止控制器拒绝继续执行时抛出的结构化异常。"""

    def __init__(
        self,
        reason: StopReason,
        *,
        budget_name: str | None = None,
        limit: int | None = None,
        observed: int | float | None = None,
    ) -> None:
        self.reason = reason
        self.budget_name = budget_name
        self.limit = limit
        self.observed = observed

        if reason == StopReason.CANCELLED:
            message = "运行已收到取消请求"
        elif reason == StopReason.TOKEN_USAGE_UNKNOWN:
            message = f"{budget_name} 已配置上限，但累计 Token 用量未知，停止继续请求模型"
        else:
            message = (
                f"运行预算已耗尽：{budget_name}，"
                f"上限为 {limit}，当前或预计用量为 {observed}"
            )
        super().__init__(message)


class StopController:
    """在模型请求和工具调度前检查取消状态、运行时长及资源预算。

    控制器不修改 RunState、不访问数据库，也不发布事件。调用方负责将
    StopRequested 转换为持久化状态和运行时事件。

    检查只发生在执行边界，不能中断已经发出的模型请求或正在运行的工具；
    对在途操作的超时与取消，需要由模型适配器和工具执行后端负责。
    """

    def __init__(self, *, clock: Callable[[], datetime] | None = None) -> None:
        # 注入时钟以便确定性测试；生产环境默认使用带 UTC 时区的系统时间。
        self._clock = clock or (lambda: datetime.now(UTC))

    def check_before_model_call(self, state: RunState) -> None:
        """在每次模型请求前检查取消、运行时长、模型轮数和 Token 预算。"""
        self._check_cancelled(state)
        self._check_runtime_budget(state)

        # step_count 是已消耗轮数；达到上限后，下一轮将使预算超限。
        if state.step_count >= state.budget.max_model_steps:
            raise StopRequested(
                StopReason.BUDGET_EXHAUSTED,
                budget_name="max_model_steps",
                limit=state.budget.max_model_steps,
                observed=state.step_count + 1,
            )

        self._check_token_budgets(state)

    def check_before_tool_call(
        self,
        state: RunState,
        *,
        requested_count: int = 1,
    ) -> None:
        """在工具调度前预检整批调用，避免批量请求部分越过工具次数上限。"""
        if isinstance(requested_count, bool) or not isinstance(requested_count, int):
            raise TypeError("requested_count 必须是整数")
        if requested_count <= 0:
            raise ValueError("requested_count 必须大于 0")

        self._check_cancelled(state)
        self._check_runtime_budget(state)

        # 先计算整批调用后的总数，再决定是否放行；不会只放行批次的一部分。
        projected_count = state.tool_call_count + requested_count
        if projected_count > state.budget.max_tool_calls:
            raise StopRequested(
                StopReason.BUDGET_EXHAUSTED,
                budget_name="max_tool_calls",
                limit=state.budget.max_tool_calls,
                observed=projected_count,
            )

    def check_runtime(self, state: RunState) -> None:
        """单独检查取消请求和墙钟运行时长，可用于长操作之间的轮询。"""
        self._check_cancelled(state)
        self._check_runtime_budget(state)

    @staticmethod
    def _check_cancelled(state: RunState) -> None:
        """取消优先于预算检查，确保收到取消请求后不再启动新操作。"""
        if state.cancel_requested_at is not None or state.status in {
            RunStatus.CANCELLING,
            RunStatus.CANCELLED,
        }:
            raise StopRequested(StopReason.CANCELLED)

    def _check_runtime_budget(self, state: RunState) -> None:
        """根据首次启动时间计算墙钟时长；尚未启动的排队任务没有耗时。"""
        if state.started_at is None:
            return

        now = normalize_utc_timestamp(self._clock(), "clock")
        if now < state.started_at:
            raise ValueError("停止控制器时钟不能早于运行 started_at")

        elapsed_seconds = (now - state.started_at).total_seconds()
        if elapsed_seconds >= state.budget.max_runtime_seconds:
            raise StopRequested(
                StopReason.BUDGET_EXHAUSTED,
                budget_name="max_runtime_seconds",
                limit=state.budget.max_runtime_seconds,
                observed=elapsed_seconds,
            )

    @staticmethod
    def _check_token_budgets(state: RunState) -> None:
        """只在配置了对应上限时检查用量；未知值不能被当成零。

        第一次模型请求前尚无历史用量，因此允许发出首个请求。完成至少一轮后，
        如果供应商仍未提供某个已配置预算对应的计数，则安全停止后续模型请求。
        """
        limits = (
            ("max_input_tokens", state.budget.max_input_tokens, state.token_usage.input_tokens),
            ("max_output_tokens", state.budget.max_output_tokens, state.token_usage.output_tokens),
        )
        for budget_name, limit, observed in limits:
            if limit is None:
                continue

            if observed is None:
                if state.step_count > 0:
                    raise StopRequested(
                        StopReason.TOKEN_USAGE_UNKNOWN,
                        budget_name=budget_name,
                        limit=limit,
                    )
                continue

            # 当前用量达到上限后，不再发起可能继续增加该项用量的新模型请求。
            if observed >= limit:
                raise StopRequested(
                    StopReason.BUDGET_EXHAUSTED,
                    budget_name=budget_name,
                    limit=limit,
                    observed=observed,
                )
