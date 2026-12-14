"""协调 SQLite 快照校验与中断运行的安全重新入队。"""

from collections.abc import Callable
from datetime import UTC, datetime
from enum import StrEnum
from uuid import UUID

from forge.events import (
    RunStatusChangedData,
    RuntimeEventType,
    ToolCallReconciledData,
)
from forge.models import Message, MessageRole, RunState, RunStatus, ToolResult
from forge.persistence import (
    RunConflictError,
    RunNotFoundError,
    RuntimeEventDraft,
    SQLiteRuntimeStore,
    StoredMessage,
    ToolInvocationConflictError,
    ToolInvocationReconciliationDraft,
    ToolInvocationResultDraft,
    ToolInvocationStatus,
)
from forge.runtime.recovery_planner import (
    RecoveryActionKind,
    RecoveryPlan,
    RecoveryPlanner,
)
from forge.validation import normalize_utc_timestamp


class ToolReconciliationResolution(StrEnum):
    """人工核对未知工具执行结果时允许选择的明确结论。"""

    NOT_EXECUTED = "not_executed"  # 已确认外部操作没有发生，允许重新执行。
    SUCCEEDED = "succeeded"  # 已确认外部操作成功，并补录成功结果。
    FAILED = "failed"  # 已确认外部操作失败，并补录结构化错误结果。


class RecoveryBlockedError(RuntimeError):
    """恢复计划存在未通过的安全检查，原运行状态保持不变。"""

    def __init__(self, plan: RecoveryPlan) -> None:
        self.plan = plan
        details = "；".join(issue.message for issue in plan.issues)
        super().__init__(details or "恢复安全检查未通过，任务保持 interrupted 状态")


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
    ) -> None:
        if not isinstance(runtime_store, SQLiteRuntimeStore):
            raise TypeError("runtime_store 必须是 SQLiteRuntimeStore 实例")
        if planner is not None and not isinstance(planner, RecoveryPlanner):
            raise TypeError("planner 必须是 RecoveryPlanner 实例")
        if clock is not None and not callable(clock):
            raise TypeError("clock 必须可调用")

        self._runtime_store = runtime_store
        self._clock = clock or (lambda: datetime.now(UTC))
        self._planner = planner or RecoveryPlanner(clock=self._clock)

    def inspect(self, run_id: UUID) -> RecoveryPlan:
        """检查中断运行或此前已安全重新入队的运行，不修改数据库。"""
        state = self._get_recoverable_run(run_id)
        return self._build_plan(state)

    def reconcile_tool_call(
        self,
        run_id: UUID,
        tool_call_id: UUID,
        *,
        resolution: ToolReconciliationResolution,
        result: ToolResult | None = None,
        note: str | None = None,
    ) -> RunState:
        """人工核对一个结果未知的非 replay_safe 调用，并原子记录结论。

        NOT_EXECUTED 会把调用标记为可重新执行；SUCCEEDED / FAILED 会把
        人工提供的结果与 tool 消息、运行计数和审计事件放入同一事务。
        调用方必须先验证外部事实，并在未来 API 层完成操作者授权。
        """
        if not isinstance(run_id, UUID) or not isinstance(tool_call_id, UUID):
            raise TypeError("run_id 和 tool_call_id 必须是 UUID")
        try:
            resolution = ToolReconciliationResolution(resolution)
        except (TypeError, ValueError) as error:
            raise ValueError("不支持的工具对账结论") from error

        state = self._get_recoverable_run(run_id)
        if state.status != RunStatus.INTERRUPTED:
            raise RunConflictError("只能对 interrupted 状态的任务执行人工对账")

        plan = self._build_plan(state)
        if not plan.validation.checkpoint_verified or not any(
            action.tool_call_id == tool_call_id
            and action.kind == RecoveryActionKind.MANUAL_REVIEW
            for action in plan.actions
        ):
            raise ToolInvocationConflictError(
                "指定工具调用当前不处于可人工核对的未知结果状态"
            )

        invocation = self._runtime_store.get_tool_invocation(run_id, tool_call_id)
        if (
            invocation is None
            or invocation.status != ToolInvocationStatus.EXECUTING
            or invocation.replay_safe
        ):
            raise ToolInvocationConflictError(
                "只有结果未知且不允许自动重放的 executing 调用才能人工核对"
            )

        timestamp = self._now()
        result_message: Message | None = None
        result_draft: ToolInvocationResultDraft | None = None
        reconciliation_drafts: tuple[ToolInvocationReconciliationDraft, ...] = ()

        if resolution == ToolReconciliationResolution.NOT_EXECUTED:
            if result is not None:
                raise ValueError("确认未执行时不能提供工具结果")
            reconciled_state = state.record_tool_reconciliation(
                result_recorded=False,
                at=timestamp,
            )
            reconciliation_drafts = (
                ToolInvocationReconciliationDraft(
                    tool_call_id=tool_call_id,
                    reconciled_at=timestamp,
                ),
            )
            result_message_id = None
        else:
            if not isinstance(result, ToolResult):
                raise TypeError("确认工具成功或失败时必须提供 ToolResult")
            if result.tool_call_id != tool_call_id or result.name != invocation.name:
                raise ValueError("人工补录的 ToolResult 必须匹配原始工具调用 ID 和名称")
            if resolution == ToolReconciliationResolution.SUCCEEDED and result.error is not None:
                raise ValueError("succeeded 结论必须提供成功内容，不能包含 error")
            if resolution == ToolReconciliationResolution.FAILED and result.error is None:
                raise ValueError("failed 结论必须提供结构化 error")

            output = result.error.message if result.error is not None else result.content
            if output is None:
                raise ValueError("人工补录的 ToolResult 缺少输出内容")
            try:
                output_size = len(output.encode("utf-8"))
            except UnicodeEncodeError as error:
                raise ValueError("人工补录的工具结果不是有效的 UTF-8 文本") from error
            if output_size > state.budget.max_tool_output_bytes:
                raise ValueError("人工补录的工具结果超过运行预算中的输出字节限制")

            result_message = Message(
                role=MessageRole.TOOL,
                content=output,
                name=invocation.name,
                tool_call_id=tool_call_id,
                is_error=result.error is not None,
                created_at=timestamp,
            )
            result_draft = ToolInvocationResultDraft(
                tool_call_id=tool_call_id,
                result_message_id=result_message.id,
                result=result,
                finished_at=timestamp,
            )
            reconciled_state = state.record_tool_reconciliation(
                result_recorded=True,
                at=timestamp,
            )
            result_message_id = result_message.id

        event = RuntimeEventDraft(
            run_id=state.run_id,
            session_id=state.session_id,
            type=RuntimeEventType.TOOL_CALL_RECONCILED,
            created_at=timestamp,
            state_revision=reconciled_state.revision,
            data=ToolCallReconciledData(
                tool_call_id=tool_call_id,
                name=invocation.name,
                resolution=resolution.value,
                result_message_id=result_message_id,
                note=note,
            ),
        )
        messages = (result_message,) if result_message is not None else ()
        result_drafts = (result_draft,) if result_draft is not None else ()
        committed_state, _, _ = self._runtime_store.commit_run_update(
            reconciled_state,
            expected_revision=state.revision,
            messages=messages,
            events=(event,),
            tool_invocation_results=result_drafts,
            tool_invocation_reconciliations=reconciliation_drafts,
            expected_session_sequence=(
                self._runtime_store.latest_message_sequence(state.session_id)
                if messages
                else None
            ),
        )
        return committed_state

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
