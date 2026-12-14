"""中断运行的消息、工具调用和预算恢复评估测试。"""

from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest

from forge.events import (
    RunInterruptedData,
    RunStartedData,
    RuntimeEventType,
    ToolCallCompletedData,
    ToolCallStartedData,
)
from forge.models import (
    Message,
    MessageRole,
    RunBudget,
    RunState,
    RunStatus,
    ToolCall,
    ToolResult,
)
from forge.persistence import (
    RuntimeEventDraft,
    SQLiteEventStore,
    SQLiteRuntimeStore,
    ToolInvocationDraft,
    ToolInvocationResultDraft,
    ToolInvocationStatus,
)
from forge.runtime import RunRecoveryCoordinator, StopController

CREATED = datetime(2026, 12, 13, 10, 0, tzinfo=UTC)
STARTED = CREATED + timedelta(seconds=1)
NOW = STARTED + timedelta(seconds=10)
SESSION_ID = UUID("00000000-0000-0000-0000-000000000011")


@pytest.fixture
def runtime_stores(tmp_path):
    """创建共享 SQLite 数据库，并在测试后关闭事件仓储。"""
    event_store = SQLiteEventStore(tmp_path / "recovery-assessment.db")
    runtime_store = SQLiteRuntimeStore(event_store)
    yield runtime_store, event_store
    event_store.close()


def make_state(*, max_model_steps: int = 5) -> RunState:
    """创建有足够工具预算的 queued 任务。"""
    return RunState(
        session_id=SESSION_ID,
        budget=RunBudget(
            max_model_steps=max_model_steps,
            max_runtime_seconds=60,
            max_tool_calls=10,
            max_concurrent_tools=2,
            max_tool_output_bytes=1024,
        ),
        created_at=CREATED,
        updated_at=CREATED,
    )


def prepare_invocation(
    runtime_store: SQLiteRuntimeStore,
    *,
    replay_safe: bool = False,
    max_model_steps: int = 5,
):
    """创建包含一条 prepared 工具调用记录的 running 任务。"""
    queued = make_state(max_model_steps=max_model_steps)
    runtime_store.create_run(queued)
    running = queued.transition(RunStatus.RUNNING, at=STARTED)
    user_message = Message(
        role=MessageRole.USER,
        content="检查并执行工具",
        created_at=STARTED,
    )
    started_event = RuntimeEventDraft(
        run_id=queued.run_id,
        session_id=queued.session_id,
        type=RuntimeEventType.RUN_STARTED,
        data=RunStartedData(started_at=running.started_at),
        created_at=STARTED,
        state_revision=running.revision,
    )
    running, _, _ = runtime_store.commit_run_update(
        running,
        expected_revision=0,
        messages=(user_message,),
        events=(started_event,),
        expected_session_sequence=0,
    )

    call = ToolCall(name="filesystem.write_file", arguments={"path": "report.txt"})
    assistant_message = Message(
        role=MessageRole.ASSISTANT,
        content=None,
        tool_calls=(call,),
        created_at=STARTED + timedelta(seconds=1),
    )
    response_state = running.record_model_step(
        None,
        tool_call_count=1,
        at=STARTED + timedelta(seconds=1),
    )
    draft = ToolInvocationDraft.from_call(
        call,
        assistant_message_id=assistant_message.id,
        call_index=0,
        replay_safe=replay_safe,
        created_at=STARTED + timedelta(seconds=1),
    )
    response_state, _, _ = runtime_store.commit_run_update(
        response_state,
        expected_revision=running.revision,
        messages=(assistant_message,),
        tool_invocations=(draft,),
        expected_session_sequence=1,
    )
    return response_state, call


def mark_started(
    runtime_store: SQLiteRuntimeStore,
    state: RunState,
    call: ToolCall,
) -> None:
    """将调用迁移为 executing 并保存开始事件。"""
    event = RuntimeEventDraft(
        run_id=state.run_id,
        session_id=state.session_id,
        type=RuntimeEventType.TOOL_CALL_STARTED,
        data=ToolCallStartedData(tool_call_id=call.id, name=call.name),
        created_at=STARTED + timedelta(seconds=2),
        state_revision=state.revision,
    )
    runtime_store.mark_tool_invocation_started(
        state.run_id,
        call.id,
        event=event,
        at=event.created_at,
    )


def interrupt_run(
    runtime_store: SQLiteRuntimeStore,
    state: RunState,
) -> RunState:
    """将运行迁移为 interrupted 并保存中断事件。"""
    interrupted = state.transition(
        RunStatus.INTERRUPTED,
        at=STARTED + timedelta(seconds=3),
    )
    event = RuntimeEventDraft(
        run_id=state.run_id,
        session_id=state.session_id,
        type=RuntimeEventType.RUN_INTERRUPTED,
        data=RunInterruptedData(reason="测试中断"),
        created_at=STARTED + timedelta(seconds=3),
        state_revision=interrupted.revision,
    )
    committed, _, _ = runtime_store.commit_run_update(
        interrupted,
        expected_revision=state.revision,
        events=(event,),
    )
    return committed


def make_coordinator(runtime_store: SQLiteRuntimeStore) -> RunRecoveryCoordinator:
    """使用确定性时钟检查剩余运行预算。"""
    return RunRecoveryCoordinator(
        runtime_store,
        StopController(clock=lambda: NOW),
    )


def test_prepared_invocation_is_safe_to_resume(runtime_stores) -> None:
    runtime_store, _ = runtime_stores
    state, call = prepare_invocation(runtime_store)
    interrupt_run(runtime_store, state)

    assessment = make_coordinator(runtime_store).inspect_run(state.run_id)

    assert assessment.safe_to_resume is True
    assert assessment.validation.checkpoint_verified is True
    assert assessment.validation.tool_calls_reconciled is True
    assert assessment.validation.budget_available is True
    assert assessment.pending_tool_call_ids == (call.id,)
    assert assessment.replay_tool_call_ids == ()
    assert assessment.manual_review_tool_call_ids == ()
    assessment.require_safe()


def test_replay_safe_executing_invocation_is_classified_for_replay(runtime_stores) -> None:
    runtime_store, _ = runtime_stores
    state, call = prepare_invocation(runtime_store, replay_safe=True)
    mark_started(runtime_store, state, call)
    interrupt_run(runtime_store, state)

    assessment = make_coordinator(runtime_store).inspect_run(state.run_id)

    assert assessment.safe_to_resume is True
    assert assessment.pending_tool_call_ids == (call.id,)
    assert assessment.replay_tool_call_ids == (call.id,)
    assert assessment.manual_review_tool_call_ids == ()


def test_unknown_non_replay_safe_invocation_requires_manual_review(runtime_stores) -> None:
    runtime_store, _ = runtime_stores
    state, call = prepare_invocation(runtime_store, replay_safe=False)
    mark_started(runtime_store, state, call)
    interrupt_run(runtime_store, state)

    assessment = make_coordinator(runtime_store).inspect_run(state.run_id)

    assert assessment.safe_to_resume is False
    assert assessment.validation.tool_calls_reconciled is False
    assert assessment.pending_tool_call_ids == ()
    assert assessment.replay_tool_call_ids == ()
    assert assessment.manual_review_tool_call_ids == (call.id,)
    assert any("不允许自动重放" in blocker for blocker in assessment.blockers)
    with pytest.raises(ValueError, match="恢复对账未通过"):
        assessment.require_safe()


def test_completed_tool_result_is_not_scheduled_again(runtime_stores) -> None:
    runtime_store, _ = runtime_stores
    state, call = prepare_invocation(runtime_store)
    mark_started(runtime_store, state, call)
    tool_message = Message(
        role=MessageRole.TOOL,
        content="写入完成",
        name=call.name,
        tool_call_id=call.id,
        created_at=STARTED + timedelta(seconds=3),
    )
    result = ToolResult(tool_call_id=call.id, name=call.name, content="写入完成")
    next_state = state.record_tool_results(1, at=STARTED + timedelta(seconds=3))
    event = RuntimeEventDraft(
        run_id=state.run_id,
        session_id=state.session_id,
        type=RuntimeEventType.TOOL_CALL_COMPLETED,
        data=ToolCallCompletedData(
            tool_call_id=call.id,
            result_message_id=tool_message.id,
            name=call.name,
        ),
        created_at=STARTED + timedelta(seconds=3),
    )
    runtime_store.commit_run_update(
        next_state,
        expected_revision=state.revision,
        messages=(tool_message,),
        events=(event,),
        tool_invocation_results=(
            ToolInvocationResultDraft(
                tool_call_id=call.id,
                result_message_id=tool_message.id,
                result=result,
                finished_at=STARTED + timedelta(seconds=3),
            ),
        ),
        expected_session_sequence=2,
    )
    interrupt_run(runtime_store, next_state)

    assessment = make_coordinator(runtime_store).inspect_run(state.run_id)

    assert assessment.safe_to_resume is True
    assert assessment.pending_tool_call_ids == ()
    assert assessment.replay_tool_call_ids == ()
    assert assessment.completed_tool_call_ids == (call.id,)


def test_recovery_is_blocked_when_model_step_budget_is_exhausted(runtime_stores) -> None:
    runtime_store, _ = runtime_stores
    state, _ = prepare_invocation(runtime_store, max_model_steps=1)
    interrupt_run(runtime_store, state)

    assessment = make_coordinator(runtime_store).inspect_run(state.run_id)

    assert assessment.safe_to_resume is False
    assert assessment.validation.budget_available is False
    assert any("预算" in blocker for blocker in assessment.blockers)


def test_recovery_coordinator_lists_only_interrupted_runs(runtime_stores) -> None:
    runtime_store, _ = runtime_stores
    interrupted_state, _ = prepare_invocation(runtime_store)
    interrupt_run(runtime_store, interrupted_state)
    queued = make_state()
    runtime_store.create_run(queued)

    assessments = make_coordinator(runtime_store).inspect_interrupted_runs()

    assert len(assessments) == 1
    assert assessments[0].state.run_id == interrupted_state.run_id


def test_recovery_is_blocked_when_message_cursor_does_not_match_persisted_history(
    runtime_stores,
) -> None:
    runtime_store, _ = runtime_stores
    state, _ = prepare_invocation(runtime_store)
    interrupt_run(runtime_store, state)
    runtime_store.append_message(
        state.session_id,
        state.run_id,
        Message(
            role=MessageRole.USER,
            content="不应出现在已中断运行中的新输入",
            created_at=STARTED + timedelta(seconds=4),
        ),
        expected_session_sequence=2,
    )

    assessment = make_coordinator(runtime_store).inspect_run(state.run_id)

    assert assessment.safe_to_resume is False
    assert assessment.validation.checkpoint_verified is False
    assert any("message_cursor" in blocker for blocker in assessment.blockers)
