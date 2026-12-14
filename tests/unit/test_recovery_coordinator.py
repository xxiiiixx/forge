"""RecoveryCoordinator 的快照读取、校验和原子重新入队测试。"""

from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest

from forge.events import (
    RunInterruptedData,
    RunStartedData,
    RuntimeEventType,
    ToolCallReconciliationOutcome,
    ToolCallStartedData,
)
from forge.models import (
    Message,
    MessageRole,
    RunBudget,
    RunState,
    RunStatus,
    ToolCall,
    ToolError,
    ToolResult,
)
from forge.persistence import (
    RunConflictError,
    RunLeaseLostError,
    RunNotFoundError,
    RuntimeEventDraft,
    SQLiteEventStore,
    SQLiteRuntimeStore,
    ToolInvocationConflictError,
    ToolInvocationDraft,
    ToolInvocationStatus,
)
from forge.runtime import RecoveryBlockedError, RecoveryCoordinator

CREATED = datetime(2026, 12, 14, 10, 0, tzinfo=UTC)
STARTED = CREATED + timedelta(seconds=1)
NOW = CREATED + timedelta(seconds=10)
SESSION_ID = UUID("00000000-0000-0000-0000-000000000001")


@pytest.fixture
def stores(tmp_path):
    """创建共享 SQLite 仓储，并在测试后关闭数据库连接。"""
    event_store = SQLiteEventStore(tmp_path / "recovery-coordinator.db")
    runtime_store = SQLiteRuntimeStore(event_store)
    yield runtime_store, event_store
    event_store.close()


def make_state() -> RunState:
    """创建用于恢复测试的 queued 运行。"""
    return RunState(
        session_id=SESSION_ID,
        budget=RunBudget(
            max_model_steps=5,
            max_runtime_seconds=600,
            max_tool_calls=10,
            max_concurrent_tools=2,
            max_tool_output_bytes=1024,
        ),
        created_at=CREATED,
        updated_at=CREATED,
    )


def persist_interrupted_run(
    runtime_store: SQLiteRuntimeStore,
    *,
    call: ToolCall | None = None,
    replay_safe: bool = False,
    executing: bool = False,
) -> RunState:
    """持久化一个可恢复的中断运行，可选包含未完成工具调用。"""
    queued = make_state()
    runtime_store.create_run(queued)
    running = queued.transition(RunStatus.RUNNING, at=STARTED)
    user_message = Message(
        role=MessageRole.USER,
        content="执行任务",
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
    state, _, _ = runtime_store.commit_run_update(
        running,
        expected_revision=queued.revision,
        messages=(user_message,),
        events=(started_event,),
        expected_session_sequence=runtime_store.latest_message_sequence(SESSION_ID),
    )

    if call is not None:
        assistant_message = Message(
            role=MessageRole.ASSISTANT,
            content=None,
            tool_calls=(call,),
            created_at=STARTED + timedelta(seconds=1),
        )
        response_state = state.record_model_step(
            None,
            tool_call_count=1,
            at=STARTED + timedelta(seconds=1),
        )
        invocation = ToolInvocationDraft.from_call(
            call,
            assistant_message_id=assistant_message.id,
            call_index=0,
            replay_safe=replay_safe,
            created_at=STARTED + timedelta(seconds=1),
        )
        state, _, _ = runtime_store.commit_run_update(
            response_state,
            expected_revision=state.revision,
            messages=(assistant_message,),
            tool_invocations=(invocation,),
            expected_session_sequence=runtime_store.latest_message_sequence(SESSION_ID),
        )
        if executing:
            started_at = STARTED + timedelta(seconds=2)
            event = RuntimeEventDraft(
                run_id=state.run_id,
                session_id=state.session_id,
                type=RuntimeEventType.TOOL_CALL_STARTED,
                data=ToolCallStartedData(tool_call_id=call.id, name=call.name),
                created_at=started_at,
                state_revision=state.revision,
            )
            runtime_store.mark_tool_invocation_started(
                state.run_id,
                call.id,
                event=event,
                at=started_at,
            )

    interrupted = state.transition(RunStatus.INTERRUPTED, at=NOW)
    interrupted_event = RuntimeEventDraft(
        run_id=state.run_id,
        session_id=state.session_id,
        type=RuntimeEventType.RUN_INTERRUPTED,
        data=RunInterruptedData(reason="测试中断"),
        created_at=NOW,
        state_revision=interrupted.revision,
    )
    interrupted, _, _ = runtime_store.commit_run_update(
        interrupted,
        expected_revision=state.revision,
        events=(interrupted_event,),
    )
    return interrupted


def test_inspect_builds_plan_without_changing_run_state(stores) -> None:
    runtime_store, event_store = stores
    interrupted = persist_interrupted_run(runtime_store)

    plan = RecoveryCoordinator(
        runtime_store,
        clock=lambda: NOW + timedelta(seconds=1),
    ).inspect(interrupted.run_id)

    assert plan.can_resume is True
    assert plan.actions == ()
    assert runtime_store.get_run(interrupted.run_id) == interrupted
    assert [event.type for event in event_store.list_events(interrupted.run_id)] == [
        RuntimeEventType.RUN_STARTED,
        RuntimeEventType.RUN_INTERRUPTED,
    ]


def test_resume_atomically_requeues_verified_run(stores) -> None:
    runtime_store, event_store = stores
    interrupted = persist_interrupted_run(runtime_store)

    resumed = RecoveryCoordinator(
        runtime_store,
        clock=lambda: NOW + timedelta(seconds=1),
    ).resume(interrupted.run_id)

    events = event_store.list_events(interrupted.run_id)
    assert resumed.status == RunStatus.QUEUED
    assert resumed.resume_count == 1
    assert resumed.revision == interrupted.revision + 1
    assert runtime_store.get_run(interrupted.run_id) == resumed
    assert events[-1].type == RuntimeEventType.RUN_STATUS_CHANGED
    assert events[-1].state_revision == resumed.revision
    assert events[-1].data.from_status == RunStatus.INTERRUPTED
    assert events[-1].data.to_status == RunStatus.QUEUED


def test_resume_is_idempotent_after_safe_requeue(stores) -> None:
    runtime_store, event_store = stores
    interrupted = persist_interrupted_run(runtime_store)
    coordinator = RecoveryCoordinator(
        runtime_store,
        clock=lambda: NOW + timedelta(seconds=1),
    )

    queued = coordinator.resume(interrupted.run_id)
    events_after_first_resume = event_store.list_events(interrupted.run_id)
    resumed_again = coordinator.resume(interrupted.run_id)

    assert queued.status == RunStatus.QUEUED
    assert queued.resume_count == 1
    assert resumed_again == queued
    assert event_store.list_events(interrupted.run_id) == events_after_first_resume


def test_resume_blocks_unknown_non_replay_safe_tool_without_mutation(stores) -> None:
    runtime_store, event_store = stores
    call = ToolCall(
        name="filesystem.write_file",
        arguments={"path": "result.txt", "content": "hello"},
    )
    interrupted = persist_interrupted_run(
        runtime_store,
        call=call,
        replay_safe=False,
        executing=True,
    )
    events_before = event_store.list_events(interrupted.run_id)

    with pytest.raises(RecoveryBlockedError, match="必须人工核对") as error:
        RecoveryCoordinator(
            runtime_store,
            clock=lambda: NOW + timedelta(seconds=1),
        ).resume(interrupted.run_id)

    assert error.value.plan.can_resume is False
    assert error.value.plan.requires_manual_review is True
    assert runtime_store.get_run(interrupted.run_id) == interrupted
    assert event_store.list_events(interrupted.run_id) == events_before


def test_resume_allows_prepared_call_and_replay_safe_execution(stores) -> None:
    runtime_store, _ = stores
    prepared = ToolCall(
        name="filesystem.write_file",
        arguments={"path": "prepared.txt", "content": "hello"},
    )
    interrupted = persist_interrupted_run(
        runtime_store,
        call=prepared,
        replay_safe=False,
        executing=False,
    )

    plan = RecoveryCoordinator(
        runtime_store,
        clock=lambda: NOW + timedelta(seconds=1),
    ).inspect(interrupted.run_id)

    assert plan.can_resume is True
    assert plan.actions[0].kind.value == "execute"

    replayable = ToolCall(
        name="filesystem.read_file",
        arguments={"path": "readme.txt"},
    )
    another = persist_interrupted_run(
        runtime_store,
        call=replayable,
        replay_safe=True,
        executing=True,
    )
    replay_plan = RecoveryCoordinator(
        runtime_store,
        clock=lambda: NOW + timedelta(seconds=1),
    ).inspect(another.run_id)

    assert replay_plan.can_resume is True
    assert replay_plan.actions[0].kind.value == "replay"


def test_resume_rejects_missing_run_and_non_interrupted_state(stores) -> None:
    runtime_store, _ = stores
    coordinator = RecoveryCoordinator(
        runtime_store,
        clock=lambda: NOW + timedelta(seconds=1),
    )

    with pytest.raises(RunNotFoundError):
        coordinator.resume(UUID("00000000-0000-0000-0000-000000000099"))

    queued = make_state()
    runtime_store.create_run(queued)
    with pytest.raises(RunConflictError):
        coordinator.resume(queued.run_id)


def test_resume_uses_full_session_history_bounded_by_message_cursor(stores) -> None:
    runtime_store, _ = stores
    interrupted = persist_interrupted_run(runtime_store)

    # 另一个运行随后向同一会话写入消息；恢复校验不能把它并入旧运行上下文。
    later_state = make_state()
    runtime_store.create_run(later_state)
    later_running = later_state.transition(
        RunStatus.RUNNING,
        at=NOW + timedelta(seconds=1),
    )
    later_message = Message(
        role=MessageRole.USER,
        content="另一个运行",
        created_at=NOW + timedelta(seconds=1),
    )
    runtime_store.commit_run_update(
        later_running,
        expected_revision=later_state.revision,
        messages=(later_message,),
        expected_session_sequence=runtime_store.latest_message_sequence(SESSION_ID),
    )

    plan = RecoveryCoordinator(
        runtime_store,
        clock=lambda: NOW + timedelta(seconds=2),
    ).inspect(interrupted.run_id)

    assert plan.can_resume is True
    bounded = runtime_store.list_messages(
        SESSION_ID,
        through_sequence=interrupted.message_cursor,
    )
    all_messages = runtime_store.list_messages(SESSION_ID)

    assert bounded[-1].sequence == interrupted.message_cursor
    assert len(all_messages) == len(bounded) + 1

def test_reconciliation_defaults_to_deny_without_authorizer(stores) -> None:
    runtime_store, event_store = stores
    call = ToolCall(name="filesystem.write_file", arguments={"path": "result.txt"})
    interrupted = persist_interrupted_run(
        runtime_store,
        call=call,
        replay_safe=False,
        executing=True,
    )
    events_before = event_store.list_events(interrupted.run_id)
    invocation_before = runtime_store.get_tool_invocation(interrupted.run_id, call.id)

    coordinator = RecoveryCoordinator(
        runtime_store,
        clock=lambda: NOW + timedelta(seconds=1),
    )
    with pytest.raises(PermissionError, match="默认拒绝"):
        coordinator.reconcile_tool_call(
            interrupted.run_id,
            call.id,
            outcome=ToolCallReconciliationOutcome.CONFIRMED_NOT_EXECUTED,
            reviewer_id="operator-1",
            evidence_summary="外部系统审计记录确认请求未被接收",
        )

    assert runtime_store.get_run(interrupted.run_id) == interrupted
    assert runtime_store.get_tool_invocation(interrupted.run_id, call.id) == invocation_before
    assert event_store.list_events(interrupted.run_id) == events_before


def test_reconcile_confirmed_not_executed_allows_first_execution(stores) -> None:
    runtime_store, event_store = stores
    call = ToolCall(name="filesystem.write_file", arguments={"path": "result.txt"})
    interrupted = persist_interrupted_run(
        runtime_store,
        call=call,
        replay_safe=False,
        executing=True,
    )
    coordinator = RecoveryCoordinator(
        runtime_store,
        clock=lambda: NOW + timedelta(seconds=1),
        reconciliation_authorizer=(
            lambda state, invocation, reviewer, outcome, evidence, result: True
        ),
    )

    reconciled = coordinator.reconcile_tool_call(
        interrupted.run_id,
        call.id,
        outcome=ToolCallReconciliationOutcome.CONFIRMED_NOT_EXECUTED,
        reviewer_id="operator-1",
        evidence_summary="执行后端审计确认没有创建文件",
    )

    invocation = runtime_store.get_tool_invocation(interrupted.run_id, call.id)
    events = event_store.list_events(interrupted.run_id)
    plan = coordinator.inspect(interrupted.run_id)
    assert reconciled.status == RunStatus.INTERRUPTED
    assert reconciled.revision == interrupted.revision + 1
    assert reconciled.tool_result_count == 0
    assert invocation is not None
    assert invocation.status == ToolInvocationStatus.NOT_EXECUTED
    assert invocation.finished_at == NOW + timedelta(seconds=1)
    assert invocation.result is None
    assert plan.can_resume is True
    assert plan.actions[0].kind.value == "execute"
    assert events[-1].type == RuntimeEventType.TOOL_CALL_RECONCILED
    assert events[-1].data.outcome == ToolCallReconciliationOutcome.CONFIRMED_NOT_EXECUTED
    assert events[-1].data.reviewer_id == "operator-1"
    assert events[-1].data.result_message_id is None


def test_reconcile_confirmed_success_persists_result_and_reuses_it(stores) -> None:
    runtime_store, event_store = stores
    call = ToolCall(name="filesystem.write_file", arguments={"path": "result.txt"})
    interrupted = persist_interrupted_run(
        runtime_store,
        call=call,
        replay_safe=False,
        executing=True,
    )
    result = ToolResult(
        tool_call_id=call.id,
        name=call.name,
        content="文件已存在，内容为 hello",
    )
    coordinator = RecoveryCoordinator(
        runtime_store,
        clock=lambda: NOW + timedelta(seconds=1),
        reconciliation_authorizer=(
            lambda state, invocation, reviewer, outcome, evidence, result: True
        ),
    )

    reconciled = coordinator.reconcile_tool_call(
        interrupted.run_id,
        call.id,
        outcome=ToolCallReconciliationOutcome.CONFIRMED_SUCCEEDED,
        reviewer_id="operator-2",
        evidence_summary="工作区校验确认文件内容与预期一致",
        result=result,
    )

    invocation = runtime_store.get_tool_invocation(interrupted.run_id, call.id)
    messages = runtime_store.list_messages(SESSION_ID, run_id=interrupted.run_id)
    events = event_store.list_events(interrupted.run_id)
    plan = coordinator.inspect(interrupted.run_id)
    assert reconciled.status == RunStatus.INTERRUPTED
    assert reconciled.tool_result_count == 1
    assert invocation is not None
    assert invocation.status == ToolInvocationStatus.SUCCEEDED
    assert invocation.result == result
    assert messages[-1].message.role == MessageRole.TOOL
    assert messages[-1].message.content == result.content
    assert plan.can_resume is True
    assert plan.actions[0].kind.value == "reuse_result"
    assert [event.type for event in events[-2:]] == [
        RuntimeEventType.TOOL_CALL_RECONCILED,
        RuntimeEventType.TOOL_CALL_COMPLETED,
    ]
    assert events[-2].data.result_message_id == messages[-1].message.id


def test_reconcile_confirmed_failure_persists_structured_error(stores) -> None:
    runtime_store, event_store = stores
    call = ToolCall(name="filesystem.write_file", arguments={"path": "result.txt"})
    interrupted = persist_interrupted_run(
        runtime_store,
        call=call,
        replay_safe=False,
        executing=True,
    )
    result = ToolResult(
        tool_call_id=call.id,
        name=call.name,
        error=ToolError(code="permission_denied", message="文件系统拒绝写入"),
    )
    coordinator = RecoveryCoordinator(
        runtime_store,
        clock=lambda: NOW + timedelta(seconds=1),
        reconciliation_authorizer=(
            lambda state, invocation, reviewer, outcome, evidence, result: True
        ),
    )

    reconciled = coordinator.reconcile_tool_call(
        interrupted.run_id,
        call.id,
        outcome=ToolCallReconciliationOutcome.CONFIRMED_FAILED,
        reviewer_id="operator-3",
        evidence_summary="执行日志记录了权限拒绝且未产生写入",
        result=result,
    )

    invocation = runtime_store.get_tool_invocation(interrupted.run_id, call.id)
    events = event_store.list_events(interrupted.run_id)
    plan = coordinator.inspect(interrupted.run_id)
    assert reconciled.tool_result_count == 1
    assert invocation is not None
    assert invocation.status == ToolInvocationStatus.FAILED
    assert invocation.result == result
    assert plan.can_resume is True
    assert plan.actions[0].kind.value == "reuse_result"
    assert [event.type for event in events[-2:]] == [
        RuntimeEventType.TOOL_CALL_RECONCILED,
        RuntimeEventType.TOOL_CALL_FAILED,
    ]
    assert events[-1].data.error_code == "permission_denied"


def test_reconciliation_rejects_replay_safe_or_non_executing_calls(stores) -> None:
    runtime_store, _ = stores
    replayable = ToolCall(name="filesystem.read_file", arguments={"path": "README.md"})
    interrupted = persist_interrupted_run(
        runtime_store,
        call=replayable,
        replay_safe=True,
        executing=True,
    )
    coordinator = RecoveryCoordinator(
        runtime_store,
        clock=lambda: NOW + timedelta(seconds=1),
        reconciliation_authorizer=(
            lambda state, invocation, reviewer, outcome, evidence, result: True
        ),
    )

    with pytest.raises(ToolInvocationConflictError, match="replay_safe"):
        coordinator.reconcile_tool_call(
            interrupted.run_id,
            replayable.id,
            outcome=ToolCallReconciliationOutcome.CONFIRMED_NOT_EXECUTED,
            reviewer_id="operator-1",
            evidence_summary="不应进入人工对账",
        )

def test_reconciliation_rolls_back_result_message_state_and_audit_together(
    stores,
    monkeypatch,
) -> None:
    runtime_store, event_store = stores
    call = ToolCall(name="filesystem.write_file", arguments={"path": "result.txt"})
    interrupted = persist_interrupted_run(
        runtime_store,
        call=call,
        replay_safe=False,
        executing=True,
    )
    invocation_before = runtime_store.get_tool_invocation(interrupted.run_id, call.id)
    messages_before = runtime_store.list_messages(SESSION_ID, run_id=interrupted.run_id)
    events_before = event_store.list_events(interrupted.run_id)
    coordinator = RecoveryCoordinator(
        runtime_store,
        clock=lambda: NOW + timedelta(seconds=1),
        reconciliation_authorizer=(
            lambda state, invocation, reviewer, outcome, evidence, result: True
        ),
    )

    def fail_audit_insert(connection, events):
        raise RuntimeError("模拟人工对账审计事件写入失败")

    monkeypatch.setattr(event_store, "append_many_in_transaction", fail_audit_insert)
    result = ToolResult(
        tool_call_id=call.id,
        name=call.name,
        content="人工确认文件已写入",
    )
    with pytest.raises(RuntimeError, match="审计事件写入失败"):
        coordinator.reconcile_tool_call(
            interrupted.run_id,
            call.id,
            outcome=ToolCallReconciliationOutcome.CONFIRMED_SUCCEEDED,
            reviewer_id="operator-rollback",
            evidence_summary="外部文件校验确认写入成功",
            result=result,
        )

    assert runtime_store.get_run(interrupted.run_id) == interrupted
    assert runtime_store.get_tool_invocation(interrupted.run_id, call.id) == invocation_before
    assert runtime_store.list_messages(SESSION_ID, run_id=interrupted.run_id) == messages_before
    assert event_store.list_events(interrupted.run_id) == events_before

def test_reconciliation_rejects_a_still_active_worker_lease(stores) -> None:
    runtime_store, _ = stores
    queued = make_state()
    runtime_store.create_run(queued)
    worker = runtime_store.register_worker(
        "active-review-worker",
        lease_seconds=60,
        now=STARTED,
    )
    lease = runtime_store.claim_run(
        queued.run_id,
        worker.worker_id,
        worker.lease_token,
        now=STARTED,
    )
    running = queued.transition(RunStatus.RUNNING, at=STARTED)
    user_message = Message(
        role=MessageRole.USER,
        content="执行任务",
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
        expected_revision=queued.revision,
        messages=(user_message,),
        events=(started_event,),
        expected_session_sequence=0,
        lease_token=lease.lease_token,
        lease_at=STARTED,
    )
    call = ToolCall(name="filesystem.write_file", arguments={"path": "active.txt"})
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
    invocation_draft = ToolInvocationDraft.from_call(
        call,
        assistant_message_id=assistant_message.id,
        call_index=0,
        replay_safe=False,
        created_at=STARTED + timedelta(seconds=1),
    )
    response_state, _, _ = runtime_store.commit_run_update(
        response_state,
        expected_revision=running.revision,
        messages=(assistant_message,),
        tool_invocations=(invocation_draft,),
        expected_session_sequence=1,
        lease_token=lease.lease_token,
        lease_at=STARTED + timedelta(seconds=1),
    )
    started_at = STARTED + timedelta(seconds=2)
    tool_started_event = RuntimeEventDraft(
        run_id=queued.run_id,
        session_id=queued.session_id,
        type=RuntimeEventType.TOOL_CALL_STARTED,
        data=ToolCallStartedData(tool_call_id=call.id, name=call.name),
        created_at=started_at,
        state_revision=response_state.revision,
    )
    runtime_store.mark_tool_invocation_started(
        queued.run_id,
        call.id,
        event=tool_started_event,
        at=started_at,
        lease_token=lease.lease_token,
        lease_at=started_at,
    )
    interrupted = response_state.transition(RunStatus.INTERRUPTED, at=NOW)
    runtime_store.save_run(
        interrupted,
        expected_revision=response_state.revision,
        lease_token=lease.lease_token,
        lease_at=NOW,
    )
    coordinator = RecoveryCoordinator(
        runtime_store,
        clock=lambda: NOW + timedelta(seconds=1),
        reconciliation_authorizer=(
            lambda state, invocation, reviewer, outcome, evidence, result: True
        ),
    )

    with pytest.raises(RunLeaseLostError, match="需要有效 fencing token"):
        coordinator.reconcile_tool_call(
            interrupted.run_id,
            call.id,
            outcome=ToolCallReconciliationOutcome.CONFIRMED_NOT_EXECUTED,
            reviewer_id="operator-active-lease",
            evidence_summary="不应在 Worker 租约仍有效时进行人工核对",
        )
    assert runtime_store.get_run(interrupted.run_id) == interrupted
    invocation = runtime_store.get_tool_invocation(interrupted.run_id, call.id)
    assert invocation is not None
    assert invocation.status == ToolInvocationStatus.EXECUTING

