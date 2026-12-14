"""RecoveryPlanner 的纯恢复决策与持久化快照校验测试。"""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest

from forge.models import (
    Message,
    MessageRole,
    ResumeValidation,
    RunBudget,
    RunState,
    RunStatus,
    ToolCall,
    ToolError,
    ToolResult,
)
from forge.persistence import (
    StoredMessage,
    StoredToolInvocation,
    ToolInvocationDraft,
    ToolInvocationStatus,
)
from forge.runtime.recovery_planner import (
    RecoveryActionKind,
    RecoveryPlanner,
)

CREATED = datetime(2026, 12, 14, 8, 0, tzinfo=UTC)
STARTED = CREATED + timedelta(seconds=1)
INTERRUPTED = CREATED + timedelta(seconds=3)
NOW = CREATED + timedelta(seconds=5)


def make_budget(**overrides) -> RunBudget:
    """创建可覆盖限制的标准运行预算。"""
    values = {
        "max_model_steps": 5,
        "max_runtime_seconds": 60,
        "max_tool_calls": 10,
        "max_concurrent_tools": 2,
        "max_tool_output_bytes": 4096,
    }
    values.update(overrides)
    return RunBudget(**values)


def make_interrupted_state(
    *,
    message_cursor: int,
    tool_call_count: int = 1,
    tool_result_count: int = 0,
    step_count: int = 1,
    budget: RunBudget | None = None,
) -> RunState:
    """通过合法状态迁移创建带有中断时间的任务快照。"""
    queued = RunState(
        session_id=uuid4(),
        budget=budget or make_budget(),
        created_at=CREATED,
        updated_at=CREATED,
    )
    running = queued.transition(RunStatus.RUNNING, at=STARTED)
    interrupted = running.transition(RunStatus.INTERRUPTED, at=INTERRUPTED)
    values = interrupted.model_dump(mode="python")
    values.update(
        message_cursor=message_cursor,
        tool_call_count=tool_call_count,
        tool_result_count=tool_result_count,
        step_count=step_count,
    )
    return RunState.model_validate(values)


def make_snapshot(
    status: ToolInvocationStatus = ToolInvocationStatus.PREPARED,
    *,
    replay_safe: bool = False,
):
    """构造一组互相关联的运行状态、消息和工具调用记录。"""
    session_id = uuid4()
    run_id = uuid4()
    call = ToolCall(name="filesystem.read_file", arguments={"path": "README.md"})
    user = Message(role=MessageRole.USER, content="读取 README")
    assistant = Message(
        role=MessageRole.ASSISTANT,
        content=None,
        tool_calls=(call,),
    )
    messages = [
        StoredMessage(
            session_id=session_id,
            run_id=run_id,
            sequence=1,
            message=user,
        ),
        StoredMessage(
            session_id=session_id,
            run_id=run_id,
            sequence=2,
            message=assistant,
        ),
    ]

    result = None
    result_message_id = None
    started_at = None
    finished_at = None
    if status in {
        ToolInvocationStatus.EXECUTING,
        ToolInvocationStatus.SUCCEEDED,
        ToolInvocationStatus.FAILED,
    }:
        started_at = STARTED
    if status in {ToolInvocationStatus.SUCCEEDED, ToolInvocationStatus.FAILED}:
        finished_at = INTERRUPTED - timedelta(milliseconds=1)
        result_message_id = uuid4()
        if status == ToolInvocationStatus.FAILED:
            result = ToolResult(
                tool_call_id=call.id,
                name=call.name,
                error=ToolError(code="tool_failed", message="工具执行失败"),
            )
        else:
            result = ToolResult(
                tool_call_id=call.id,
                name=call.name,
                content="README 内容",
            )
        messages.append(
            StoredMessage(
                session_id=session_id,
                run_id=run_id,
                sequence=3,
                message=Message(
                    id=result_message_id,
                    role=MessageRole.TOOL,
                    content=(
                        result.error.message if result.error is not None else result.content
                    ),
                    name=call.name,
                    tool_call_id=call.id,
                    is_error=result.error is not None,
                ),
            )
        )

    draft = ToolInvocationDraft.from_call(
        call,
        assistant_message_id=assistant.id,
        call_index=0,
        replay_safe=replay_safe,
        created_at=CREATED,
    )
    invocation = StoredToolInvocation(
        run_id=run_id,
        tool_call_id=call.id,
        assistant_message_id=assistant.id,
        call_index=0,
        name=call.name,
        arguments_sha256=draft.arguments_sha256,
        replay_safe=replay_safe,
        status=status,
        created_at=CREATED,
        started_at=started_at,
        finished_at=finished_at,
        result_message_id=result_message_id,
        result=result,
    )
    state = make_interrupted_state(
        message_cursor=messages[-1].sequence,
        tool_call_count=1,
        tool_result_count=int(result is not None),
    ).model_copy(update={"run_id": run_id, "session_id": session_id})
    return state, tuple(messages), invocation


def make_planner() -> RecoveryPlanner:
    """固定恢复检查时间，避免预算测试依赖系统时钟。"""
    return RecoveryPlanner(clock=lambda: NOW)


def test_prepared_invocation_can_be_executed_after_recovery() -> None:
    state, messages, invocation = make_snapshot()

    plan = make_planner().plan(state, messages, (invocation,))

    assert plan.can_resume is True
    assert plan.state_revision == state.revision
    assert plan.message_cursor == state.message_cursor
    assert plan.validation == ResumeValidation(
        checkpoint_verified=True,
        tool_calls_reconciled=True,
        budget_available=True,
    )
    assert [(item.tool_call_id, item.kind) for item in plan.actions] == [
        (invocation.tool_call_id, RecoveryActionKind.EXECUTE)
    ]
    assert plan.issues == ()


def test_reconciled_not_executed_invocation_can_be_executed_after_recovery() -> None:
    state, messages, invocation = make_snapshot(
        ToolInvocationStatus.RECONCILED_NOT_EXECUTED,
        replay_safe=False,
    )

    plan = make_planner().plan(state, messages, (invocation,))

    assert plan.can_resume is True
    assert plan.requires_manual_review is False
    assert plan.actions[0].kind == RecoveryActionKind.EXECUTE
    assert "人工核实" in plan.actions[0].reason


def test_replay_safe_executing_invocation_can_be_replayed() -> None:
    state, messages, invocation = make_snapshot(
        ToolInvocationStatus.EXECUTING,
        replay_safe=True,
    )

    plan = make_planner().plan(state, messages, (invocation,))

    assert plan.can_resume is True
    assert plan.actions[0].kind == RecoveryActionKind.REPLAY


def test_unknown_non_replay_safe_invocation_requires_manual_review() -> None:
    state, messages, invocation = make_snapshot(
        ToolInvocationStatus.EXECUTING,
        replay_safe=False,
    )

    plan = make_planner().plan(state, messages, (invocation,))

    assert plan.can_resume is False
    assert plan.requires_manual_review is True
    assert plan.validation.tool_calls_reconciled is False
    assert plan.actions[0].kind == RecoveryActionKind.MANUAL_REVIEW
    assert any(issue.code == "tool_outcome_unknown" for issue in plan.issues)


@pytest.mark.parametrize(
    "status",
    [ToolInvocationStatus.SUCCEEDED, ToolInvocationStatus.FAILED],
)
def test_terminal_invocation_reuses_persisted_result(
    status: ToolInvocationStatus,
) -> None:
    state, messages, invocation = make_snapshot(status)

    plan = make_planner().plan(state, messages, (invocation,))

    assert plan.can_resume is True
    assert plan.actions[0].kind == RecoveryActionKind.REUSE_RESULT


def test_planner_rejects_assistant_call_without_invocation_record() -> None:
    state, messages, _ = make_snapshot()

    plan = make_planner().plan(state, messages, ())

    assert plan.can_resume is False
    assert plan.validation.checkpoint_verified is False
    assert any(issue.code == "tool_invocation_missing" for issue in plan.issues)


def test_planner_rejects_tool_argument_digest_mismatch() -> None:
    state, messages, invocation = make_snapshot()
    tampered = invocation.model_copy(update={"arguments_sha256": "0" * 64})

    plan = make_planner().plan(state, messages, (tampered,))

    assert plan.can_resume is False
    assert any(issue.code == "tool_arguments_mismatch" for issue in plan.issues)


def test_planner_rejects_tool_result_message_content_mismatch() -> None:
    state, messages, invocation = make_snapshot(ToolInvocationStatus.SUCCEEDED)
    tampered_message = messages[-1].model_copy(
        update={
            "message": messages[-1].message.model_copy(update={"content": "被篡改的内容"})
        }
    )

    plan = make_planner().plan(state, (*messages[:-1], tampered_message), (invocation,))

    assert plan.can_resume is False
    assert any(issue.code == "tool_result_mismatch" for issue in plan.issues)


def test_planner_rejects_run_state_counter_mismatch() -> None:
    state, messages, invocation = make_snapshot(ToolInvocationStatus.SUCCEEDED)
    tampered_state = state.model_copy(update={"tool_result_count": 0})

    plan = make_planner().plan(tampered_state, messages, (invocation,))

    assert plan.can_resume is False
    assert any(issue.code == "run_tool_result_count_mismatch" for issue in plan.issues)


def test_planner_rejects_message_cursor_mismatch() -> None:
    state, messages, invocation = make_snapshot()
    tampered_state = state.model_copy(update={"message_cursor": 99})

    plan = make_planner().plan(tampered_state, messages, (invocation,))

    assert plan.can_resume is False
    assert any(issue.code == "message_cursor_mismatch" for issue in plan.issues)


def test_planner_blocks_ambiguous_assistant_turn_without_finish_reason() -> None:
    session_id = uuid4()
    run_id = uuid4()
    state = make_interrupted_state(
        message_cursor=2,
        tool_call_count=0,
        tool_result_count=0,
    ).model_copy(update={"run_id": run_id, "session_id": session_id})
    messages = (
        StoredMessage(
            session_id=session_id,
            run_id=run_id,
            sequence=1,
            message=Message(role=MessageRole.USER, content="执行任务"),
        ),
        StoredMessage(
            session_id=session_id,
            run_id=run_id,
            sequence=2,
            message=Message(role=MessageRole.ASSISTANT, content="任务已完成"),
        ),
    )

    plan = make_planner().plan(state, messages, ())

    assert plan.can_resume is False
    assert any(issue.code == "ambiguous_assistant_turn" for issue in plan.issues)


def test_planner_rejects_exhausted_model_step_budget() -> None:
    state, messages, invocation = make_snapshot()
    budget = make_budget(max_model_steps=1)
    tampered_state = state.model_copy(update={"budget": budget})

    plan = make_planner().plan(tampered_state, messages, (invocation,))

    assert plan.can_resume is False
    assert plan.validation.budget_available is False
    assert any(issue.code == "model_step_budget_exhausted" for issue in plan.issues)


def test_planner_rejects_runtime_budget_exhausted_during_downtime() -> None:
    state, messages, invocation = make_snapshot()
    budget = make_budget(max_runtime_seconds=4)
    tampered_state = state.model_copy(update={"budget": budget})

    plan = make_planner().plan(tampered_state, messages, (invocation,))

    assert plan.can_resume is False
    assert any(issue.code == "runtime_budget_exhausted" for issue in plan.issues)


def test_planner_rejects_unknown_configured_token_budget() -> None:
    state, messages, invocation = make_snapshot()
    budget = make_budget(max_input_tokens=100)
    tampered_state = state.model_copy(update={"budget": budget})

    plan = make_planner().plan(tampered_state, messages, (invocation,))

    assert plan.can_resume is False
    assert any(issue.code == "token_usage_unknown" for issue in plan.issues)


def test_planner_rejects_configured_cost_budget_without_cost_ledger() -> None:
    state, messages, invocation = make_snapshot()
    budget = make_budget(max_estimated_cost_usd=Decimal("1.00"))
    tampered_state = state.model_copy(update={"budget": budget})

    plan = make_planner().plan(tampered_state, messages, (invocation,))

    assert plan.can_resume is False
    assert any(issue.code == "cost_budget_unverifiable" for issue in plan.issues)


def test_planner_only_accepts_interrupted_runs() -> None:
    state, messages, invocation = make_snapshot()
    running = state.model_copy(update={"status": RunStatus.RUNNING})

    with pytest.raises(ValueError, match="interrupted"):
        make_planner().plan(running, messages, (invocation,))

def test_planner_rejects_unverifiable_nonzero_checkpoint() -> None:
    state, messages, invocation = make_snapshot()
    tampered_state = state.model_copy(update={"checkpoint_seq": 1})

    plan = make_planner().plan(tampered_state, messages, (invocation,))

    assert plan.can_resume is False
    assert plan.validation.checkpoint_verified is False
    assert any(issue.code == "checkpoint_unavailable" for issue in plan.issues)


def test_planner_rejects_non_user_initial_run_message() -> None:
    state, messages, invocation = make_snapshot()
    tampered_first = messages[0].model_copy(
        update={"message": messages[0].message.model_copy(update={"role": MessageRole.ASSISTANT})}
    )

    plan = make_planner().plan(state, (tampered_first, *messages[1:]), (invocation,))

    assert plan.can_resume is False
    assert any(issue.code == "initial_user_message_missing" for issue in plan.issues)


def test_planner_verifies_complete_session_history_through_cursor() -> None:
    state, messages, invocation = make_snapshot()
    later = StoredMessage(
        session_id=state.session_id,
        run_id=uuid4(),
        sequence=messages[-1].sequence + 1,
        message=Message(role=MessageRole.USER, content="后续消息"),
    )

    plan = make_planner().plan(
        state,
        messages,
        (invocation,),
        session_messages=(*messages, later),
    )

    assert plan.can_resume is False
    assert any(issue.code == "session_message_after_cursor" for issue in plan.issues)


def test_planner_rejects_session_history_sequence_gap() -> None:
    state, messages, invocation = make_snapshot()
    missing_middle = messages[-1].model_copy(update={"sequence": 4})

    plan = make_planner().plan(
        state,
        messages,
        (invocation,),
        session_messages=(messages[0], missing_middle),
    )

    assert plan.can_resume is False
    assert any(issue.code == "session_message_sequence_gap" for issue in plan.issues)
