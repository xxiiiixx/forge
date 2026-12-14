"""根据持久化快照生成安全的任务恢复决策；本模块不执行任何工具。"""

from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from enum import StrEnum
from uuid import UUID

from pydantic import Field

from forge.base import ImmutableModel
from forge.models import MessageRole, ResumeValidation, RunState, RunStatus, ToolCall
from forge.persistence import (
    StoredMessage,
    StoredToolInvocation,
    ToolInvocationDraft,
    ToolInvocationStatus,
)
from forge.validation import normalize_utc_timestamp


class RecoveryActionKind(StrEnum):
    """恢复时对单次工具调用采取的处理方式。"""

    EXECUTE = "execute"  # 工具尚未越过执行边界，可以首次执行。
    REPLAY = "replay"  # 工具明确声明可重放，可以重新执行。
    REUSE_RESULT = "reuse_result"  # 已有最终结果，直接沿用持久化消息。
    MANUAL_REVIEW = "manual_review"  # 结果未知且不可安全重放，必须人工核对。


class RecoveryAction(ImmutableModel):
    """针对单次工具调用生成的恢复动作建议。"""

    tool_call_id: UUID = Field(description="需要处理的 Forge 工具调用 ID")
    kind: RecoveryActionKind = Field(description="恢复动作类别")
    reason: str = Field(min_length=1, description="采取该动作的原因")


class RecoveryIssue(ImmutableModel):
    """阻止自动恢复或要求人工核对的结构化问题。"""

    code: str = Field(min_length=1, description="稳定的问题代码")
    message: str = Field(min_length=1, description="不包含敏感数据的问题说明")
    tool_call_id: UUID | None = Field(
        default=None,
        description="问题关联的工具调用；运行级问题为空",
    )


class RecoveryPlan(ImmutableModel):
    """纯恢复决策结果；是否允许恢复由 ResumeValidation 决定。"""

    run_id: UUID = Field(description="待恢复的运行 ID")
    state_revision: int = Field(ge=0, strict=True, description="生成计划时的 RunState revision")
    message_cursor: int = Field(ge=0, strict=True, description="生成计划时已验证的消息游标")
    actions: tuple[RecoveryAction, ...] = Field(
        default_factory=tuple,
        description="按原始调用顺序排列的工具处理建议",
    )
    issues: tuple[RecoveryIssue, ...] = Field(
        default_factory=tuple,
        description="检查过程中发现的问题",
    )
    validation: ResumeValidation = Field(description="RunState.resume 所需的安全检查结果")

    @property
    def can_resume(self) -> bool:
        """只有检查点、工具对账和剩余预算全部通过时才能恢复。"""
        return (
            self.validation.checkpoint_verified
            and self.validation.tool_calls_reconciled
            and self.validation.budget_available
        )

    @property
    def requires_manual_review(self) -> bool:
        """是否存在必须人工核对的工具调用。"""
        return any(action.kind == RecoveryActionKind.MANUAL_REVIEW for action in self.actions)


class RecoveryPlanner:
    """验证中断任务或已重新入队任务的持久化快照，并输出恢复动作建议。

    Planner 不访问数据库、不修改 RunState、不调用 ToolDispatcher。
    调用方应从 SQLiteRuntimeStore 读取同一 run 的完整消息和工具调用记录。
    """

    def __init__(self, *, clock: Callable[[], datetime] | None = None) -> None:
        if clock is not None and not callable(clock):
            raise TypeError("clock 必须可调用")
        self._clock = clock or (lambda: datetime.now(UTC))

    def plan(
        self,
        state: RunState,
        messages: Sequence[StoredMessage],
        tool_invocations: Sequence[StoredToolInvocation],
        *,
        session_messages: Sequence[StoredMessage] | None = None,
    ) -> RecoveryPlan:
        """验证一个 interrupted 快照，并返回工具调用的恢复动作建议。

        session_messages 可提供 message_cursor 以内的完整会话历史，以便恢复协调器
        验证旧上下文和本次运行消息都能从 SQLite 重建。
        """
        if not isinstance(state, RunState):
            raise TypeError("state 必须是 RunState 实例")
        resumable_queue = (
            state.status == RunStatus.QUEUED
            and state.resume_count > 0
            and state.last_interrupted_at is not None
        )
        if state.status != RunStatus.INTERRUPTED and not resumable_queue:
            raise ValueError("RecoveryPlanner 只接受 interrupted 或已恢复重新入队的任务")

        message_items = tuple(messages)
        invocation_items = tuple(tool_invocations)
        session_items = tuple(session_messages) if session_messages is not None else None
        if any(not isinstance(item, StoredMessage) for item in message_items):
            raise TypeError("messages 中的每一项都必须是 StoredMessage")
        if any(not isinstance(item, StoredToolInvocation) for item in invocation_items):
            raise TypeError(
                "tool_invocations 中的每一项都必须是 StoredToolInvocation"
            )
        if session_items is not None and any(
            not isinstance(item, StoredMessage) for item in session_items
        ):
            raise TypeError("session_messages 中的每一项都必须是 StoredMessage")

        issues: list[RecoveryIssue] = []
        actions: list[RecoveryAction] = []
        checkpoint_verified = True
        tool_calls_reconciled = True

        def checkpoint_issue(
            code: str,
            message: str,
            *,
            tool_call_id: UUID | None = None,
        ) -> None:
            nonlocal checkpoint_verified, tool_calls_reconciled
            checkpoint_verified = False
            tool_calls_reconciled = False
            issues.append(
                RecoveryIssue(code=code, message=message, tool_call_id=tool_call_id)
            )

        def tool_issue(
            code: str,
            message: str,
            *,
            tool_call_id: UUID | None = None,
        ) -> None:
            nonlocal tool_calls_reconciled
            tool_calls_reconciled = False
            issues.append(
                RecoveryIssue(code=code, message=message, tool_call_id=tool_call_id)
            )

        # 当前版本尚无检查点仓储；非零序号不能被误认为已经验证。
        if state.checkpoint_seq != 0:
            checkpoint_issue(
                "checkpoint_unavailable",
                "当前仓储尚未实现检查点读取，无法验证非零 checkpoint_seq",
            )

        # 运行消息按会话序号排序；同一会话的其他运行可能占据中间序号。
        ordered_messages = tuple(sorted(message_items, key=lambda item: item.sequence))
        message_by_id: dict[UUID, StoredMessage] = {}
        message_sequences: set[int] = set()
        for stored in ordered_messages:
            if stored.run_id != state.run_id or stored.session_id != state.session_id:
                checkpoint_issue(
                    "message_ownership_mismatch",
                    "消息的 run_id 或 session_id 与待恢复任务不一致",
                )
            if stored.message.id in message_by_id:
                checkpoint_issue("duplicate_message_id", "持久化消息 ID 重复")
            else:
                message_by_id[stored.message.id] = stored
            if stored.sequence in message_sequences:
                checkpoint_issue("duplicate_message_sequence", "运行消息序号重复")
            message_sequences.add(stored.sequence)

        if not ordered_messages:
            checkpoint_issue("checkpoint_messages_missing", "运行没有可验证的持久化消息")
        else:
            if ordered_messages[0].message.role != MessageRole.USER:
                checkpoint_issue(
                    "initial_user_message_missing",
                    "运行的第一条持久化消息不是 user 输入",
                )
            if ordered_messages[-1].sequence != state.message_cursor:
                checkpoint_issue(
                    "message_cursor_mismatch",
                    "RunState.message_cursor 与该运行最后一条持久化消息不一致",
                )

        if session_items is not None:
            ordered_session = tuple(
                sorted(session_items, key=lambda item: item.sequence)
            )
            session_by_id: dict[UUID, StoredMessage] = {}
            session_sequences: set[int] = set()
            for stored in ordered_session:
                if stored.session_id != state.session_id:
                    checkpoint_issue(
                        "session_message_ownership_mismatch",
                        "会话历史中存在不属于当前 session_id 的消息",
                    )
                if stored.sequence > state.message_cursor:
                    checkpoint_issue(
                        "session_message_after_cursor",
                        "会话历史包含 message_cursor 之后的消息",
                    )
                if stored.message.id in session_by_id or stored.sequence in session_sequences:
                    checkpoint_issue(
                        "duplicate_session_message",
                        "可重建的会话历史包含重复消息 ID 或序号",
                    )
                session_by_id[stored.message.id] = stored
                session_sequences.add(stored.sequence)

            if not ordered_session or ordered_session[-1].sequence != state.message_cursor:
                checkpoint_issue(
                    "session_message_cursor_mismatch",
                    "完整会话历史未能覆盖运行 message_cursor",
                )
            if ordered_session and ordered_session[0].sequence != 1:
                checkpoint_issue(
                    "session_message_history_incomplete",
                    "会话历史缺少最早的持久化消息",
                )
            if any(
                current.sequence != previous.sequence + 1
                for previous, current in zip(ordered_session, ordered_session[1:], strict=False)
            ):
                checkpoint_issue(
                    "session_message_sequence_gap",
                    "会话历史存在序号缺口，无法完整重建上下文",
                )
            if any(
                session_by_id.get(stored.message.id) != stored
                for stored in ordered_messages
            ):
                checkpoint_issue(
                    "run_message_missing_from_session",
                    "运行消息未全部包含在可重建的会话历史中",
                )

        assistant_calls: dict[UUID, tuple[StoredMessage, int, ToolCall]] = {}
        assistant_tool_call_count = 0
        assistant_message_count = 0
        tool_messages: dict[UUID, StoredMessage] = {}
        for stored in ordered_messages:
            message = stored.message
            if message.role == MessageRole.ASSISTANT:
                assistant_message_count += 1
                for call_index, call in enumerate(message.tool_calls):
                    assistant_tool_call_count += 1
                    if call.id in assistant_calls:
                        checkpoint_issue(
                            "duplicate_assistant_tool_call_id",
                            "assistant 消息中的工具调用 ID 重复",
                            tool_call_id=call.id,
                        )
                    else:
                        assistant_calls[call.id] = (stored, call_index, call)
            elif message.role == MessageRole.TOOL:
                if message.tool_call_id in tool_messages:
                    checkpoint_issue(
                        "duplicate_tool_result_message",
                        "同一工具调用存在多条结果消息",
                        tool_call_id=message.tool_call_id,
                    )
                else:
                    tool_messages[message.tool_call_id] = stored

        if assistant_message_count != state.step_count:
            checkpoint_issue(
                "model_step_count_mismatch",
                "模型轮数与当前运行持久化的 assistant 消息数量不一致",
            )

        invocation_by_id: dict[UUID, StoredToolInvocation] = {}
        invocation_positions: set[tuple[UUID, int]] = set()
        for invocation in invocation_items:
            if invocation.run_id != state.run_id:
                checkpoint_issue(
                    "tool_invocation_ownership_mismatch",
                    "工具调用记录不属于待恢复任务",
                    tool_call_id=invocation.tool_call_id,
                )
            if invocation.tool_call_id in invocation_by_id:
                checkpoint_issue(
                    "duplicate_tool_invocation",
                    "工具调用持久化记录重复",
                    tool_call_id=invocation.tool_call_id,
                )
                continue
            invocation_by_id[invocation.tool_call_id] = invocation

            position = (invocation.assistant_message_id, invocation.call_index)
            if position in invocation_positions:
                checkpoint_issue(
                    "duplicate_tool_invocation_position",
                    "同一 assistant 消息中的工具调用位置重复",
                    tool_call_id=invocation.tool_call_id,
                )
            invocation_positions.add(position)

            source = message_by_id.get(invocation.assistant_message_id)
            call_entry = assistant_calls.get(invocation.tool_call_id)
            if source is None or source.message.role != MessageRole.ASSISTANT:
                checkpoint_issue(
                    "assistant_message_missing",
                    "工具调用记录引用的 assistant 消息不存在",
                    tool_call_id=invocation.tool_call_id,
                )
            elif (
                call_entry is None
                or call_entry[0].message.id != invocation.assistant_message_id
                or call_entry[1] != invocation.call_index
            ):
                checkpoint_issue(
                    "assistant_tool_call_mismatch",
                    "工具调用记录与 assistant 消息中的调用 ID 或顺序不一致",
                    tool_call_id=invocation.tool_call_id,
                )
            else:
                call = call_entry[2]
                expected = ToolInvocationDraft.from_call(
                    call,
                    assistant_message_id=invocation.assistant_message_id,
                    call_index=invocation.call_index,
                    replay_safe=invocation.replay_safe,
                    created_at=invocation.created_at,
                )
                if (
                    invocation.name != call.name
                    or invocation.arguments_sha256 != expected.arguments_sha256
                ):
                    checkpoint_issue(
                        "tool_arguments_mismatch",
                        "工具名称或参数摘要与原始 assistant 调用不一致",
                        tool_call_id=invocation.tool_call_id,
                    )

            self._validate_result_message(
                invocation,
                message_by_id,
                tool_messages,
                checkpoint_issue,
            )

        for call_id in assistant_calls:
            if call_id not in invocation_by_id:
                checkpoint_issue(
                    "tool_invocation_missing",
                    "assistant 请求的工具调用没有对应的持久化执行记录",
                    tool_call_id=call_id,
                )

        for call_id in tool_messages:
            invocation = invocation_by_id.get(call_id)
            if (
                invocation is None
                or invocation.status
                not in {ToolInvocationStatus.SUCCEEDED, ToolInvocationStatus.FAILED}
                or invocation.result_message_id != tool_messages[call_id].message.id
            ):
                checkpoint_issue(
                    "orphan_tool_result_message",
                    "tool 结果消息没有对应的终态工具调用记录",
                    tool_call_id=call_id,
                )

        terminal_count = sum(
            invocation.status
            in {ToolInvocationStatus.SUCCEEDED, ToolInvocationStatus.FAILED}
            for invocation in invocation_by_id.values()
        )
        if assistant_tool_call_count != len(invocation_by_id):
            checkpoint_issue(
                "tool_call_count_mismatch",
                "assistant 工具调用数量与持久化调用记录数量不一致",
            )
        if state.tool_call_count != len(invocation_items):
            checkpoint_issue(
                "run_tool_call_count_mismatch",
                "RunState.tool_call_count 与持久化工具调用记录数量不一致",
            )
        if state.tool_result_count != terminal_count:
            checkpoint_issue(
                "run_tool_result_count_mismatch",
                "RunState.tool_result_count 与已持久化工具结果数量不一致",
            )
        if len(tool_messages) != terminal_count:
            checkpoint_issue(
                "tool_result_message_count_mismatch",
                "工具终态记录数量与 tool 结果消息数量不一致",
            )

        # 没有 finish_reason 的 assistant 文本可能是最终回答，也可能是失败响应。
        # 在状态终态提交前崩溃时，不能仅凭消息内容猜测应该结束还是继续。
        if ordered_messages:
            last_message = ordered_messages[-1].message
            if last_message.role == MessageRole.ASSISTANT and not last_message.tool_calls:
                checkpoint_issue(
                    "ambiguous_assistant_turn",
                    "最后一条 assistant 消息缺少 finish_reason，无法确认任务应完成还是失败",
                )

        # 只为通过关联校验的记录生成动作；最终执行前仍必须检查整个 plan.can_resume。
        assistant_sequences = {
            message_id: stored.sequence for message_id, stored in message_by_id.items()
        }
        ordered_invocations = sorted(
            invocation_by_id.values(),
            key=lambda item: (
                assistant_sequences.get(item.assistant_message_id, 0),
                item.call_index,
            ),
        )
        for invocation in (ordered_invocations if checkpoint_verified else ()):
            source = message_by_id.get(invocation.assistant_message_id)
            call_entry = assistant_calls.get(invocation.tool_call_id)
            if (
                source is None
                or call_entry is None
                or call_entry[0].message.id != invocation.assistant_message_id
                or call_entry[1] != invocation.call_index
                or invocation.name != call_entry[2].name
            ):
                continue

            if invocation.status in {
                ToolInvocationStatus.PREPARED,
                ToolInvocationStatus.RECONCILED_NOT_EXECUTED,
            }:
                reason = (
                    "调用已持久化但尚未越过工具执行边界"
                    if invocation.status == ToolInvocationStatus.PREPARED
                    else "人工核实工具未产生副作用，允许重新执行"
                )
                actions.append(
                    RecoveryAction(
                        tool_call_id=invocation.tool_call_id,
                        kind=RecoveryActionKind.EXECUTE,
                        reason=reason,
                    )
                )
            elif invocation.status == ToolInvocationStatus.EXECUTING:
                if invocation.replay_safe:
                    actions.append(
                        RecoveryAction(
                            tool_call_id=invocation.tool_call_id,
                            kind=RecoveryActionKind.REPLAY,
                            reason="工具明确声明结果未知时可以安全重放",
                        )
                    )
                else:
                    actions.append(
                        RecoveryAction(
                            tool_call_id=invocation.tool_call_id,
                            kind=RecoveryActionKind.MANUAL_REVIEW,
                            reason="工具执行结果未知，且工具未声明可以安全重放",
                        )
                    )
                    tool_issue(
                        "tool_outcome_unknown",
                        "工具可能已经产生副作用，必须人工核对后才能恢复",
                        tool_call_id=invocation.tool_call_id,
                    )
            else:
                actions.append(
                    RecoveryAction(
                        tool_call_id=invocation.tool_call_id,
                        kind=RecoveryActionKind.REUSE_RESULT,
                        reason="工具最终结果与 tool 消息已持久化，无需再次执行",
                    )
                )

        now = normalize_utc_timestamp(self._clock(), "clock")
        if now < state.updated_at:
            raise ValueError("RecoveryPlanner 时钟不能早于运行状态 updated_at")
        budget_available = self._check_budget(state, now, issues)

        validation = ResumeValidation(
            checkpoint_verified=checkpoint_verified,
            tool_calls_reconciled=tool_calls_reconciled,
            budget_available=budget_available,
        )
        return RecoveryPlan(
            run_id=state.run_id,
            state_revision=state.revision,
            message_cursor=state.message_cursor,
            actions=tuple(actions),
            issues=tuple(issues),
            validation=validation,
        )

    @staticmethod
    def _validate_result_message(
        invocation: StoredToolInvocation,
        message_by_id: dict[UUID, StoredMessage],
        tool_messages: dict[UUID, StoredMessage],
        add_issue: Callable[..., None],
    ) -> None:
        """验证工具终态记录、ToolResult 与 tool 消息的内容和关联。"""
        is_terminal = invocation.status in {
            ToolInvocationStatus.SUCCEEDED,
            ToolInvocationStatus.FAILED,
        }
        if not is_terminal:
            if invocation.tool_call_id in tool_messages:
                add_issue(
                    "unexpected_tool_result_message",
                    "非终态工具调用不应已经存在 tool 结果消息",
                    tool_call_id=invocation.tool_call_id,
                )
            return

        result = invocation.result
        stored_message = (
            message_by_id.get(invocation.result_message_id)
            if invocation.result_message_id is not None
            else None
        )
        if result is None or stored_message is None:
            add_issue(
                "tool_result_missing",
                "工具终态记录缺少可验证的 ToolResult 或结果消息",
                tool_call_id=invocation.tool_call_id,
            )
            return

        message = stored_message.message
        expected_content = result.error.message if result.error is not None else result.content
        if (
            result.tool_call_id != invocation.tool_call_id
            or result.name != invocation.name
            or message.role != MessageRole.TOOL
            or message.tool_call_id != invocation.tool_call_id
            or message.name != invocation.name
            or message.content != expected_content
            or message.is_error != (result.error is not None)
        ):
            add_issue(
                "tool_result_mismatch",
                "持久化 ToolResult 与 tool 消息的调用 ID、名称或内容不一致",
                tool_call_id=invocation.tool_call_id,
            )
            return

        assistant_message = message_by_id.get(invocation.assistant_message_id)
        if (
            assistant_message is not None
            and stored_message.sequence <= assistant_message.sequence
        ):
            add_issue(
                "tool_result_order_invalid",
                "工具结果消息必须位于对应 assistant 调用消息之后",
                tool_call_id=invocation.tool_call_id,
            )
        if tool_messages.get(invocation.tool_call_id) != stored_message:
            add_issue(
                "tool_result_message_link_mismatch",
                "工具调用记录引用的结果消息与按 ToolCall ID 找到的消息不一致",
                tool_call_id=invocation.tool_call_id,
            )

    @staticmethod
    def _check_budget(
        state: RunState,
        now: datetime,
        issues: list[RecoveryIssue],
    ) -> bool:
        """按 StopController 的边界规则验证恢复后至少还能发起下一轮模型请求。"""
        available = True

        def reject(code: str, message: str) -> None:
            nonlocal available
            available = False
            issues.append(RecoveryIssue(code=code, message=message))

        if state.started_at is None:
            reject("run_start_time_missing", "中断任务缺少 started_at，无法验证运行时长预算")
        else:
            elapsed = (now - state.started_at).total_seconds()
            if elapsed >= state.budget.max_runtime_seconds:
                reject("runtime_budget_exhausted", "任务运行时长已达到预算上限")

        if state.step_count >= state.budget.max_model_steps:
            reject("model_step_budget_exhausted", "任务已耗尽模型轮数预算")

        if state.tool_call_count > state.budget.max_tool_calls:
            reject("tool_call_budget_invalid", "已预留工具调用数量超过预算上限")

        token_limits = (
            ("max_input_tokens", state.budget.max_input_tokens, state.token_usage.input_tokens),
            ("max_output_tokens", state.budget.max_output_tokens, state.token_usage.output_tokens),
        )
        for name, limit, observed in token_limits:
            if limit is None:
                continue
            if observed is None and state.step_count > 0:
                reject("token_usage_unknown", f"{name} 已配置上限，但累计用量未知")
            elif observed is not None and observed >= limit:
                reject("token_budget_exhausted", f"{name} 已达到预算上限")

        # RunState 当前没有累计费用字段，不能声称已验证费用预算。
        if state.budget.max_estimated_cost_usd is not None:
            reject(
                "cost_budget_unverifiable",
                "已配置费用上限，但当前运行状态没有可验证的累计费用",
            )

        return available
