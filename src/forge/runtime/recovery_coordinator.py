"""协调 SQLite 快照校验与中断运行的安全重新入队。"""

from collections.abc import Callable
from datetime import UTC, datetime
from uuid import UUID

from forge.events import (
    RunStatusChangedData,
    RuntimeEventType,
    ToolCallReconciliationOutcome,
)
from forge.models import RunState, RunStatus, ToolResult
from forge.persistence import (
    RunConflictError,
    RunNotFoundError,
    RuntimeEventDraft,
    SQLiteRuntimeStore,
    StoredMessage,
    StoredToolInvocation,
    ToolInvocationConflictError,
    ToolInvocationStatus,
)
from forge.runtime.recovery_planner import (
    RecoveryActionKind,
    RecoveryPlan,
    RecoveryPlanner,
)
from forge.validation import normalize_utc_timestamp


class RecoveryBlockedError(RuntimeError):
    """恢复计划存在未通过的安全检查，原运行状态保持不变。"""

    def __init__(self, plan: RecoveryPlan) -> None:
        self.plan = plan
        details = "；".join(issue.message for issue in plan.issues)
        super().__init__(details or "恢复安全检查未通过，任务保持 interrupted 状态")


ToolReconciliationAuthorizer = Callable[
    [
        RunState,
        StoredToolInvocation,
        str,
        ToolCallReconciliationOutcome,
        str,
        ToolResult | None,
    ],
    bool,
]


class RecoveryCoordinator:
    """读取持久化快照、调用 RecoveryPlanner，并原子地重新入队。

    本协调器不执行工具。它只允许 can_resume=True 的运行迁移为 queued；
    工具调用的首次执行、安全重放和结果复用由 AgentRuntime.resume() 处理。
    """

    _MESSAGE_PAGE_SIZE = 1000

    def __init__(
        self,
        runtime_store: SQLiteRuntimeStore,
        *,
        planner: RecoveryPlanner | None = None,
        clock: Callable[[], datetime] | None = None,
        reconciliation_authorizer: ToolReconciliationAuthorizer | None = None,
    ) -> None:
        if not isinstance(runtime_store, SQLiteRuntimeStore):
            raise TypeError("runtime_store 必须是 SQLiteRuntimeStore 实例")
        if planner is not None and not isinstance(planner, RecoveryPlanner):
            raise TypeError("planner 必须是 RecoveryPlanner 实例")
        if clock is not None and not callable(clock):
            raise TypeError("clock 必须可调用")
        if reconciliation_authorizer is not None and not callable(
            reconciliation_authorizer
        ):
            raise TypeError("reconciliation_authorizer 必须可调用")

        self._runtime_store = runtime_store
        self._clock = clock or (lambda: datetime.now(UTC))
        self._planner = planner or RecoveryPlanner(clock=self._clock)
        self._reconciliation_authorizer = reconciliation_authorizer

    def inspect(self, run_id: UUID) -> RecoveryPlan:
        """检查中断运行或此前已安全重新入队的运行，不修改数据库。"""
        state = self._get_recoverable_run(run_id)
        return self._build_plan(state)

    def reconcile_tool_call(
        self,
        run_id: UUID,
        tool_call_id: UUID,
        *,
        outcome: ToolCallReconciliationOutcome,
        reviewer_id: str,
        evidence_summary: str,
        result: ToolResult | None = None,
    ) -> RunState:
        """经授权后人工核对未知工具结果，并保留不可变审计事件。

        未配置授权回调时默认拒绝。宿主应用必须将 reviewer_id 绑定到已认证
        操作者，并在回调中执行相应权限策略；本协调器不信任调用方自行声明身份。
        """
        if not isinstance(run_id, UUID) or not isinstance(tool_call_id, UUID):
            raise TypeError("run_id 和 tool_call_id 必须是 UUID")
        try:
            outcome = ToolCallReconciliationOutcome(outcome)
        except (TypeError, ValueError) as error:
            raise ValueError("outcome 不是支持的人工对账结果") from error
        if (
            not isinstance(reviewer_id, str)
            or not reviewer_id
            or reviewer_id != reviewer_id.strip()
            or len(reviewer_id) > 128
        ):
            raise ValueError("reviewer_id 必须是 1 到 128 字符且无首尾空白的操作者标识")
        if (
            not isinstance(evidence_summary, str)
            or not evidence_summary.strip()
            or evidence_summary != evidence_summary.strip()
            or len(evidence_summary) > 2000
        ):
            raise ValueError("evidence_summary 必须是 1 到 2000 字符且无首尾空白的核对依据")
        if result is not None and not isinstance(result, ToolResult):
            raise TypeError("result 必须是 ToolResult 或 None")

        state = self._get_recoverable_run(run_id)
        if state.status != RunStatus.INTERRUPTED:
            raise RunConflictError("人工工具对账只允许用于 interrupted 任务")
        invocation = self._runtime_store.get_tool_invocation(run_id, tool_call_id)
        if invocation is None:
            raise ToolInvocationConflictError("待人工核对的工具调用记录不存在")
        if (
            invocation.status != ToolInvocationStatus.EXECUTING
            or invocation.replay_safe
        ):
            raise ToolInvocationConflictError(
                "只有结果未知且未声明 replay_safe 的 executing 调用才能人工核对"
            )

        plan = self._build_plan(state)
        manual_action = next(
            (
                action
                for action in plan.actions
                if action.tool_call_id == tool_call_id
                and action.kind == RecoveryActionKind.MANUAL_REVIEW
            ),
            None,
        )
        if manual_action is None:
            raise RecoveryBlockedError(plan)

        if self._reconciliation_authorizer is None:
            raise PermissionError("未配置人工对账授权策略，默认拒绝")
        try:
            allowed = self._reconciliation_authorizer(
                state,
                invocation,
                reviewer_id,
                outcome,
                evidence_summary,
                result,
            )
        except Exception:
            raise PermissionError("人工对账授权检查失败，已拒绝操作") from None
        if allowed is not True:
            raise PermissionError("当前操作者未获准核对该工具调用")

        return self._runtime_store._reconcile_tool_invocation(
            run_id,
            tool_call_id,
            expected_revision=state.revision,
            outcome=outcome,
            reviewer_id=reviewer_id,
            evidence_summary=evidence_summary,
            result=result,
            at=self._now(),
        )

    def resume(self, run_id: UUID) -> RunState:
        """安全校验后重新入队；已重新入队的任务可幂等接管。"""
        state = self._get_recoverable_run(run_id)
        plan = self._build_plan(state)
        if not plan.can_resume:
            raise RecoveryBlockedError(plan)

        # 进程可能在上一次恢复入队后、运行时接管前退出。
        # 此时保持 queued 和原 revision，不重复增加 resume_count。
        if state.status == RunStatus.QUEUED:
            return state

        resumed_at = self._now()
        queued_state = state.resume(plan.validation, at=resumed_at)
        event = RuntimeEventDraft(
            run_id=queued_state.run_id,
            session_id=queued_state.session_id,
            type=RuntimeEventType.RUN_STATUS_CHANGED,
            created_at=resumed_at,
            state_revision=queued_state.revision,
            data=RunStatusChangedData(
                from_status=RunStatus.INTERRUPTED,
                to_status=RunStatus.QUEUED,
                reason="恢复校验通过，任务重新入队",
            ),
        )
        committed_state, _, _ = self._runtime_store.commit_run_update(
            queued_state,
            expected_revision=state.revision,
            events=(event,),
        )
        return committed_state

    def _get_recoverable_run(self, run_id: UUID) -> RunState:
        """加载中断运行或此前已恢复入队的任务，并拒绝其他状态。"""
        if not isinstance(run_id, UUID):
            raise TypeError("run_id 必须是 UUID")
        state = self._runtime_store.get_run(run_id)
        if state is None:
            raise RunNotFoundError(f"run_id={run_id} 不存在")
        is_recovered_queue = (
            state.status == RunStatus.QUEUED
            and state.resume_count > 0
            and state.last_interrupted_at is not None
        )
        if state.status != RunStatus.INTERRUPTED and not is_recovered_queue:
            raise RunConflictError("只有 interrupted 或已恢复重新入队的任务才能执行恢复")
        return state

    def _build_plan(self, state: RunState) -> RecoveryPlan:
        """读取同一运行的消息、完整会话历史和调用日志，生成纯恢复计划。"""
        run_messages = self._list_messages(
            state.session_id,
            run_id=state.run_id,
        )
        session_messages = self._list_messages(
            state.session_id,
            through_sequence=state.message_cursor,
        )
        invocations = self._runtime_store.list_tool_invocations(state.run_id)
        return self._planner.plan(
            state,
            run_messages,
            invocations,
            session_messages=session_messages,
        )

    def _list_messages(
        self,
        session_id: UUID,
        *,
        run_id: UUID | None = None,
        through_sequence: int | None = None,
    ) -> tuple[StoredMessage, ...]:
        """分页读取消息，避免恢复时受单页数量上限影响。"""
        messages: list[StoredMessage] = []
        after_sequence = 0
        while True:
            page = self._runtime_store.list_messages(
                session_id,
                after_sequence=after_sequence,
                limit=self._MESSAGE_PAGE_SIZE,
                run_id=run_id,
                through_sequence=through_sequence,
            )
            if not page:
                break
            messages.extend(page)
            after_sequence = page[-1].sequence
            if len(page) < self._MESSAGE_PAGE_SIZE:
                break
        return tuple(messages)

    def _now(self) -> datetime:
        """读取注入时钟并规范化为 UTC。"""
        return normalize_utc_timestamp(self._clock(), "clock")
