"""协调 SQLite 快照校验与中断运行的安全重新入队。"""

from collections.abc import Callable
from datetime import UTC, datetime
from uuid import UUID

from forge.events import RunStatusChangedData, RuntimeEventType
from forge.models import RunState, RunStatus
from forge.persistence import (
    RunConflictError,
    RunNotFoundError,
    RuntimeEventDraft,
    SQLiteRuntimeStore,
    StoredMessage,
)
from forge.runtime.recovery_planner import RecoveryPlan, RecoveryPlanner
from forge.validation import normalize_utc_timestamp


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
