"""只读检查中断任务是否具备安全恢复条件。"""

from uuid import UUID

from pydantic import Field, model_validator

from forge.base import ImmutableModel
from forge.models import MessageRole, ResumeValidation, RunState, RunStatus, ToolCall
from forge.persistence import (
    RunNotFoundError,
    SQLiteRuntimeStore,
    StoredMessage,
    StoredToolInvocation,
    ToolInvocationDraft,
    ToolInvocationStatus,
)
from forge.runtime.stop_controller import StopController, StopRequested


class RecoveryAssessment(ImmutableModel):
    """单个中断任务的恢复安全评估，不会修改数据库状态。"""

    state: RunState = Field(description="评估时读取的运行状态快照")
    validation: ResumeValidation = Field(description="恢复前置条件的逐项校验结果")
    invocations: tuple[StoredToolInvocation, ...] = Field(
        default_factory=tuple,
        description="按 assistant 消息和调用顺序排列的工具调用记录",
    )
    pending_tool_call_ids: tuple[UUID, ...] = Field(
        default_factory=tuple,
        description="尚无结果、且可以安全进入执行流程的调用",
    )
    replay_tool_call_ids: tuple[UUID, ...] = Field(
        default_factory=tuple,
        description="曾进入 executing、但工具明确声明可安全重放的调用",
    )
    manual_review_tool_call_ids: tuple[UUID, ...] = Field(
        default_factory=tuple,
        description="执行结果未知且不允许自动重放、必须人工对账的调用",
    )
    completed_tool_call_ids: tuple[UUID, ...] = Field(
        default_factory=tuple,
        description="已经持久化成功或失败结果的调用",
    )
    blockers: tuple[str, ...] = Field(
        default_factory=tuple,
        description="阻止自动恢复的脱敏原因",
    )

    @model_validator(mode="after")
    def validate_classification(self) -> "RecoveryAssessment":
        """确保同一调用不会同时属于互斥的恢复类别。"""
        pending = set(self.pending_tool_call_ids)
        replay = set(self.replay_tool_call_ids)
        manual = set(self.manual_review_tool_call_ids)
        completed = set(self.completed_tool_call_ids)
        if not replay.issubset(pending):
            raise ValueError("可重放调用必须同时属于待执行调用")
        if pending & manual or pending & completed or manual & completed:
            raise ValueError("工具调用恢复分类不能重叠")
        invocation_ids = {item.tool_call_id for item in self.invocations}
        if not (pending | manual | completed).issubset(invocation_ids):
            raise ValueError("恢复分类只能引用已持久化的工具调用")
        return self

    @property
    def safe_to_resume(self) -> bool:
        """只有所有校验通过且没有阻塞原因时，任务才可进入恢复流程。"""
        return (
            self.validation.checkpoint_verified
            and self.validation.tool_calls_reconciled
            and self.validation.budget_available
            and not self.blockers
        )

    def require_safe(self) -> None:
        """为后续恢复执行器提供 fail-closed 的校验入口。"""
        if self.blockers:
            raise ValueError(f"任务恢复对账未通过：{'; '.join(self.blockers)}")
        self.validation.require_safe()


class RunRecoveryCoordinator:
    """检查 interrupted 任务的消息、工具副作用记录和剩余预算。

    本协调器当前只负责只读评估，不会将任务重新入队，也不会启动工具。
    只有 prepared 调用和显式声明 replay_safe 的 executing 调用会被列为
    可自动处理；结果未知的非 replay_safe 调用始终阻止自动恢复。
    """

    def __init__(
        self,
        runtime_store: SQLiteRuntimeStore,
        stop_controller: StopController,
    ) -> None:
        if not isinstance(runtime_store, SQLiteRuntimeStore):
            raise TypeError("runtime_store 必须是 SQLiteRuntimeStore 实例")
        if not isinstance(stop_controller, StopController):
            raise TypeError("stop_controller 必须是 StopController 实例")
        self._runtime_store = runtime_store
        self._stop_controller = stop_controller

    def inspect_interrupted_runs(self, *, limit: int = 100) -> tuple[RecoveryAssessment, ...]:
        """按仓储创建顺序评估一批 interrupted 任务。"""
        states = self._runtime_store.list_runs_by_status(
            RunStatus.INTERRUPTED,
            limit=limit,
        )
        return tuple(self.inspect_run(state.run_id) for state in states)

    def inspect_run(self, run_id: UUID) -> RecoveryAssessment:
        """校验单个 interrupted 任务的消息游标、调用日志和预算。"""
        if not isinstance(run_id, UUID):
            raise TypeError("run_id 必须是 UUID")

        state = self._runtime_store.get_run(run_id)
        if state is None:
            raise RunNotFoundError(f"run_id={run_id} 不存在")
        if state.status != RunStatus.INTERRUPTED:
            raise ValueError("恢复评估只接受 interrupted 状态的任务")

        messages = self._load_run_messages(state)
        invocations = self._runtime_store.list_tool_invocations(run_id)
        message_by_id = {item.message.id: item for item in messages}
        invocation_by_id = {item.tool_call_id: item for item in invocations}

        checkpoint_blockers: list[str] = []
        tool_blockers: list[str] = []
        blockers: list[str] = []

        if not messages:
            checkpoint_blockers.append("运行没有已持久化消息")
        elif state.message_cursor != messages[-1].sequence:
            checkpoint_blockers.append("RunState.message_cursor 与最后一条运行消息不一致")

        assistant_calls: dict[UUID, tuple[StoredMessage, int, ToolCall]] = {}
        for stored_message in messages:
            message = stored_message.message
            if message.role != MessageRole.ASSISTANT:
                continue
            for call_index, call in enumerate(message.tool_calls):
                if call.id in assistant_calls:
                    tool_blockers.append(f"assistant 消息中存在重复 ToolCall ID：{call.id}")
                    continue
                assistant_calls[call.id] = (stored_message, call_index, call)

        if state.tool_call_count != len(invocations):
            tool_blockers.append("RunState.tool_call_count 与工具调用日志数量不一致")

        terminal_count = sum(
            item.status in {ToolInvocationStatus.SUCCEEDED, ToolInvocationStatus.FAILED}
            for item in invocations
        )
        if state.tool_result_count != terminal_count:
            tool_blockers.append("RunState.tool_result_count 与已完成工具结果数量不一致")

        pending_ids: list[UUID] = []
        replay_ids: list[UUID] = []
        manual_ids: list[UUID] = []
        completed_ids: list[UUID] = []

        for call_id, (assistant_record, call_index, call) in assistant_calls.items():
            invocation = invocation_by_id.get(call_id)
            if invocation is None:
                tool_blockers.append(f"工具调用缺少持久化执行记录：{call_id}")
                continue
            if (
                invocation.assistant_message_id != assistant_record.message.id
                or invocation.call_index != call_index
                or invocation.name != call.name
            ):
                tool_blockers.append(f"工具调用记录与 assistant 消息不匹配：{call_id}")
                continue

            expected = ToolInvocationDraft.from_call(
                call,
                assistant_message_id=assistant_record.message.id,
                call_index=call_index,
                replay_safe=invocation.replay_safe,
                created_at=invocation.created_at,
            )
            if expected.arguments_sha256 != invocation.arguments_sha256:
                tool_blockers.append(f"工具调用参数摘要不匹配：{call_id}")
                continue

        for invocation in invocations:
            if invocation.tool_call_id not in assistant_calls:
                tool_blockers.append(
                    f"工具调用记录引用了不存在的 assistant 调用：{invocation.tool_call_id}"
                )
                continue

            if invocation.status == ToolInvocationStatus.PREPARED:
                pending_ids.append(invocation.tool_call_id)
            elif invocation.status == ToolInvocationStatus.EXECUTING:
                if invocation.replay_safe:
                    pending_ids.append(invocation.tool_call_id)
                    replay_ids.append(invocation.tool_call_id)
                else:
                    manual_ids.append(invocation.tool_call_id)
                    tool_blockers.append(
                        f"工具执行结果未知且不允许自动重放：{invocation.tool_call_id}"
                    )
            else:
                completed_ids.append(invocation.tool_call_id)
                result_record = (
                    message_by_id.get(invocation.result_message_id)
                    if invocation.result_message_id is not None
                    else None
                )
                if result_record is None:
                    tool_blockers.append(
                        f"工具结果消息不存在：{invocation.tool_call_id}"
                    )
                    continue
                result_message = result_record.message
                expected_content = (
                    invocation.result.error.message
                    if invocation.result is not None and invocation.result.error is not None
                    else invocation.result.content if invocation.result is not None else None
                )
                if (
                    result_message.role != MessageRole.TOOL
                    or result_message.tool_call_id != invocation.tool_call_id
                    or result_message.name != invocation.name
                    or result_message.content != expected_content
                    or result_message.is_error
                    != (invocation.result is not None and invocation.result.error is not None)
                ):
                    tool_blockers.append(
                        f"工具结果记录与 tool 消息不一致：{invocation.tool_call_id}"
                    )

        for stored_message in messages:
            message = stored_message.message
            if message.role != MessageRole.TOOL or message.tool_call_id is None:
                continue
            invocation = invocation_by_id.get(message.tool_call_id)
            if invocation is None or invocation.result_message_id != message.id:
                tool_blockers.append(f"存在没有对应调用结果记录的 tool 消息：{message.id}")

        latest_state = self._runtime_store.get_run(run_id)
        if (
            latest_state is None
            or latest_state.revision != state.revision
            or latest_state.status != RunStatus.INTERRUPTED
        ):
            checkpoint_blockers.append("恢复评估期间运行状态发生变化，请重新检查")

        budget_available = True
        try:
            self._stop_controller.check_before_model_call(state)
        except StopRequested as error:
            budget_available = False
            blockers.append(f"剩余预算不允许恢复：{error.reason.value}")

        blockers.extend(checkpoint_blockers)
        blockers.extend(tool_blockers)
        validation = ResumeValidation(
            checkpoint_verified=not checkpoint_blockers,
            tool_calls_reconciled=not tool_blockers,
            budget_available=budget_available,
        )
        return RecoveryAssessment(
            state=state,
            validation=validation,
            invocations=invocations,
            pending_tool_call_ids=tuple(pending_ids),
            replay_tool_call_ids=tuple(replay_ids),
            manual_review_tool_call_ids=tuple(manual_ids),
            completed_tool_call_ids=tuple(completed_ids),
            blockers=tuple(blockers),
        )

    def _load_run_messages(self, state: RunState) -> tuple[StoredMessage, ...]:
        """按会话游标分页读取单次运行的全部消息。"""
        messages: list[StoredMessage] = []
        cursor = 0
        while True:
            page = self._runtime_store.list_messages(
                state.session_id,
                after_sequence=cursor,
                limit=1000,
                run_id=state.run_id,
            )
            if not page:
                break
            messages.extend(page)
            next_cursor = page[-1].sequence
            if next_cursor <= cursor:
                raise RuntimeError("运行消息分页游标没有向前推进")
            cursor = next_cursor
            if len(page) < 1000:
                break
        return tuple(messages)
