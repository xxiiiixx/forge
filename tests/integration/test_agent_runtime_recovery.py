"""从 SQLite 持久化快照验证 AgentRuntime 的恢复执行闭环。"""

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID

import pytest

from forge.events import (
    RunInterruptedData,
    RunStartedData,
    RuntimeEventType,
    ToolCallCompletedData,
    ToolCallReconciledData,
    ToolCallStartedData,
)
from forge.models import (
    FinishReason,
    Message,
    MessageRole,
    ModelResponse,
    RunBudget,
    RunState,
    RunStatus,
    ToolCall,
    ToolError,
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
from forge.runtime import (
    AgentRuntime,
    RecoveryBlockedError,
    RecoveryCoordinator,
    StopController,
    ToolReconciliationResolution,
)
from forge.tools import ToolDefinition, ToolDispatcher, ToolRegistry

CREATED = datetime(2026, 12, 14, 10, 0, tzinfo=UTC)
NOW = CREATED + timedelta(seconds=2)
SESSION_ID = UUID("00000000-0000-0000-0000-000000000021")


class OneResponseAdapter:
    """为恢复后的模型请求提供一个确定性最终回答。"""

    def __init__(self, response: ModelResponse) -> None:
        self.response = response
        self.requests: list[tuple[Message, ...]] = []

    async def generate(self, *, messages, tools=()):
        self.requests.append(tuple(messages))
        return self.response


def make_budget(*, max_runtime_seconds: int = 600) -> RunBudget:
    return RunBudget(
        max_model_steps=5,
        max_runtime_seconds=max_runtime_seconds,
        max_tool_calls=10,
        max_concurrent_tools=1,
        max_tool_output_bytes=1024,
    )


def make_state(*, max_runtime_seconds: int = 600) -> RunState:
    return RunState(
        session_id=SESSION_ID,
        budget=make_budget(max_runtime_seconds=max_runtime_seconds),
        created_at=CREATED,
        updated_at=CREATED,
    )


def make_tool(*, replay_safe: bool) -> ToolDefinition:
    return ToolDefinition(
        name="filesystem.read_file",
        description="读取测试文件",
        parameters={
            "type": "object",
            "properties": {"path": {"type": "string"}},
            "required": ["path"],
            "additionalProperties": False,
        },
        read_only=True,
        replay_safe=replay_safe,
    )


def allow_all(state, tool, call) -> bool:
    return True


def make_response(
    *,
    content: str | None = None,
    finish_reason: FinishReason = FinishReason.END_TURN,
    calls: tuple[ToolCall, ...] = (),
) -> ModelResponse:
    return ModelResponse(
        message=Message(
            role=MessageRole.ASSISTANT,
            content=content,
            tool_calls=calls,
        ),
        finish_reason=finish_reason,
    )


def make_runtime(
    store: SQLiteRuntimeStore,
    response: ModelResponse,
    *,
    replay_safe: bool,
    handler,
    clock=None,
    worker_lease_seconds: float = 30.0,
    heartbeat_interval_seconds: float | None = None,
):
    controller = StopController(clock=lambda: NOW)
    registry = ToolRegistry((make_tool(replay_safe=replay_safe),))
    handlers = {} if handler is None else {"filesystem.read_file": handler}
    dispatcher = ToolDispatcher(
        registry,
        handlers,
        authorizer=allow_all,
        stop_controller=controller,
    )
    adapter = OneResponseAdapter(response)
    runtime = AgentRuntime(
        adapter,
        dispatcher,
        stop_controller=controller,
        runtime_store=store,
        clock=clock or (lambda: NOW),
        worker_lease_seconds=worker_lease_seconds,
        heartbeat_interval_seconds=heartbeat_interval_seconds,
    )
    return runtime, adapter


def seed_interrupted_run(
    store: SQLiteRuntimeStore,
    *,
    call: ToolCall,
    replay_safe: bool,
    invocation_status: ToolInvocationStatus,
) -> RunState:
    """直接持久化崩溃边界，避免把测试耦合到某个进程调度时序。"""
    queued = make_state()
    store.create_run(queued)

    running = queued.transition(RunStatus.RUNNING, at=NOW)
    user = Message(role=MessageRole.USER, content="读取文件", created_at=NOW)
    started = RuntimeEventDraft(
        run_id=queued.run_id,
        session_id=queued.session_id,
        type=RuntimeEventType.RUN_STARTED,
        data=RunStartedData(started_at=NOW),
        created_at=NOW,
        state_revision=running.revision,
    )
    state, _, _ = store.commit_run_update(
        running,
        expected_revision=queued.revision,
        messages=(user,),
        events=(started,),
        expected_session_sequence=store.latest_message_sequence(SESSION_ID),
    )

    assistant = Message(
        role=MessageRole.ASSISTANT,
        content=None,
        tool_calls=(call,),
        created_at=NOW,
    )
    prepared = state.record_model_step(None, tool_call_count=1, at=NOW)
    invocation = ToolInvocationDraft.from_call(
        call,
        assistant_message_id=assistant.id,
        call_index=0,
        replay_safe=replay_safe,
        created_at=NOW,
    )
    state, _, _ = store.commit_run_update(
        prepared,
        expected_revision=state.revision,
        messages=(assistant,),
        tool_invocations=(invocation,),
        expected_session_sequence=store.latest_message_sequence(SESSION_ID),
    )

    if invocation_status in {
        ToolInvocationStatus.EXECUTING,
        ToolInvocationStatus.SUCCEEDED,
        ToolInvocationStatus.FAILED,
    }:
        event = RuntimeEventDraft(
            run_id=state.run_id,
            session_id=state.session_id,
            type=RuntimeEventType.TOOL_CALL_STARTED,
            data=ToolCallStartedData(tool_call_id=call.id, name=call.name),
            created_at=NOW,
            state_revision=state.revision,
        )
        store.mark_tool_invocation_started(
            state.run_id,
            call.id,
            event=event,
            at=NOW,
        )

    if invocation_status in {
        ToolInvocationStatus.SUCCEEDED,
        ToolInvocationStatus.FAILED,
    }:
        if invocation_status == ToolInvocationStatus.SUCCEEDED:
            result = ToolResult(
                tool_call_id=call.id,
                name=call.name,
                content="已持久化的文件内容",
            )
        else:
            from forge.models import ToolError

            result = ToolResult(
                tool_call_id=call.id,
                name=call.name,
                error=ToolError(code="tool_failed", message="读取失败"),
            )
        tool_message = Message(
            role=MessageRole.TOOL,
            content=(
                result.error.message if result.error is not None else result.content
            ),
            name=call.name,
            tool_call_id=call.id,
            is_error=result.error is not None,
            created_at=NOW,
        )
        completed = state.record_tool_results(1, at=NOW)
        if result.error is None:
            result_event = RuntimeEventDraft(
                run_id=state.run_id,
                session_id=state.session_id,
                type=RuntimeEventType.TOOL_CALL_COMPLETED,
                data=ToolCallCompletedData(
                    tool_call_id=call.id,
                    result_message_id=tool_message.id,
                    name=call.name,
                ),
                created_at=NOW,
                state_revision=completed.revision,
            )
        else:
            from forge.events import ToolCallFailedData

            result_event = RuntimeEventDraft(
                run_id=state.run_id,
                session_id=state.session_id,
                type=RuntimeEventType.TOOL_CALL_FAILED,
                data=ToolCallFailedData(
                    tool_call_id=call.id,
                    name=call.name,
                    error_code=result.error.code,
                    message=result.error.message,
                ),
                created_at=NOW,
                state_revision=completed.revision,
            )
        result_draft = ToolInvocationResultDraft(
            tool_call_id=call.id,
            result_message_id=tool_message.id,
            result=result,
            finished_at=NOW,
        )
        state, _, _ = store.commit_run_update(
            completed,
            expected_revision=state.revision,
            messages=(tool_message,),
            events=(result_event,),
            tool_invocation_results=(result_draft,),
            expected_session_sequence=store.latest_message_sequence(SESSION_ID),
        )

    interrupted = state.transition(RunStatus.INTERRUPTED, at=NOW)
    interrupted_event = RuntimeEventDraft(
        run_id=state.run_id,
        session_id=state.session_id,
        type=RuntimeEventType.RUN_INTERRUPTED,
        data=RunInterruptedData(reason="模拟进程中断"),
        created_at=NOW,
        state_revision=interrupted.revision,
    )
    interrupted, _, _ = store.commit_run_update(
        interrupted,
        expected_revision=state.revision,
        events=(interrupted_event,),
    )
    return interrupted


def reopen_store(database: Path) -> tuple[SQLiteEventStore, SQLiteRuntimeStore]:
    event_store = SQLiteEventStore(database)
    return event_store, SQLiteRuntimeStore(event_store)


@pytest.mark.asyncio
async def test_resume_executes_prepared_call_after_restart_and_takes_over_requeued_run(
    tmp_path,
) -> None:
    database = tmp_path / "prepared-recovery.db"
    event_store, store = reopen_store(database)
    call = ToolCall(name="filesystem.read_file", arguments={"path": "README.md"})
    interrupted = seed_interrupted_run(
        store,
        call=call,
        replay_safe=False,
        invocation_status=ToolInvocationStatus.PREPARED,
    )

    # 模拟上一个进程已完成安全重新入队，但在 AgentRuntime 接管前退出。
    from forge.runtime import RecoveryCoordinator

    queued = RecoveryCoordinator(store, clock=lambda: NOW).resume(interrupted.run_id)
    assert queued.status == RunStatus.QUEUED
    assert queued.resume_count == 1
    event_store.close()

    event_store, store = reopen_store(database)
    handler_calls: list[str] = []

    async def read_file(arguments):
        handler_calls.append(arguments["path"])
        return "恢复后读取的内容"

    runtime, adapter = make_runtime(
        store,
        make_response(content="任务完成"),
        replay_safe=False,
        handler=read_file,
    )
    result = await runtime.resume(interrupted.run_id)

    invocation = store.get_tool_invocation(interrupted.run_id, call.id)
    assert result.state.status == RunStatus.COMPLETED
    assert result.state.resume_count == 1
    assert invocation is not None
    assert invocation.status == ToolInvocationStatus.SUCCEEDED
    assert handler_calls == ["README.md"]
    assert [message.role for message in adapter.requests[0]] == [
        MessageRole.USER,
        MessageRole.ASSISTANT,
        MessageRole.TOOL,
    ]
    assert adapter.requests[0][-1].content == "恢复后读取的内容"
    event_store.close()


@pytest.mark.asyncio
async def test_resume_replays_only_registered_replay_safe_executing_call(tmp_path) -> None:
    database = tmp_path / "replay-recovery.db"
    event_store, store = reopen_store(database)
    call = ToolCall(name="filesystem.read_file", arguments={"path": "README.md"})
    interrupted = seed_interrupted_run(
        store,
        call=call,
        replay_safe=True,
        invocation_status=ToolInvocationStatus.EXECUTING,
    )
    event_store.close()

    event_store, store = reopen_store(database)
    handler_calls: list[str] = []

    async def read_file(arguments):
        handler_calls.append(arguments["path"])
        return "安全重放的结果"

    runtime, _ = make_runtime(
        store,
        make_response(content="任务完成"),
        replay_safe=True,
        handler=read_file,
    )
    result = await runtime.resume(interrupted.run_id)

    invocation = store.get_tool_invocation(interrupted.run_id, call.id)
    started_events = [
        event
        for event in event_store.list_events(interrupted.run_id)
        if event.type == RuntimeEventType.TOOL_CALL_STARTED
    ]
    assert result.state.status == RunStatus.COMPLETED
    assert invocation is not None
    assert invocation.status == ToolInvocationStatus.SUCCEEDED
    assert handler_calls == ["README.md"]
    assert len(started_events) == 2
    event_store.close()


@pytest.mark.asyncio
async def test_resume_reuses_committed_result_without_reexecuting_tool(tmp_path) -> None:
    database = tmp_path / "reuse-result-recovery.db"
    event_store, store = reopen_store(database)
    call = ToolCall(name="filesystem.read_file", arguments={"path": "README.md"})
    interrupted = seed_interrupted_run(
        store,
        call=call,
        replay_safe=True,
        invocation_status=ToolInvocationStatus.SUCCEEDED,
    )
    event_store.close()

    event_store, store = reopen_store(database)
    handler_calls: list[str] = []

    async def read_file(arguments):
        handler_calls.append(arguments["path"])
        return "不应再次出现"

    runtime, adapter = make_runtime(
        store,
        make_response(content="任务完成"),
        replay_safe=True,
        handler=read_file,
    )
    result = await runtime.resume(interrupted.run_id)

    assert result.state.status == RunStatus.COMPLETED
    assert handler_calls == []
    assert adapter.requests[0][-1].content == "已持久化的文件内容"
    assert result.state.tool_result_count == 1
    event_store.close()


@pytest.mark.asyncio
async def test_resume_blocks_unknown_non_replay_safe_call_without_side_effects(tmp_path) -> None:
    database = tmp_path / "manual-review-recovery.db"
    event_store, store = reopen_store(database)
    call = ToolCall(name="filesystem.read_file", arguments={"path": "README.md"})
    interrupted = seed_interrupted_run(
        store,
        call=call,
        replay_safe=False,
        invocation_status=ToolInvocationStatus.EXECUTING,
    )
    event_store.close()

    event_store, store = reopen_store(database)
    handler_calls: list[str] = []

    async def read_file(arguments):
        handler_calls.append(arguments["path"])
        return "不应执行"

    runtime, _ = make_runtime(
        store,
        make_response(content="不应请求模型"),
        replay_safe=False,
        handler=read_file,
    )
    with pytest.raises(RecoveryBlockedError) as error:
        await runtime.resume(interrupted.run_id)

    assert error.value.plan.requires_manual_review is True
    assert store.get_run(interrupted.run_id).status == RunStatus.INTERRUPTED
    assert handler_calls == []
    assert event_store.list_events(interrupted.run_id)[-1].type == RuntimeEventType.RUN_INTERRUPTED
    event_store.close()


@pytest.mark.asyncio
async def test_manual_reconciliation_confirmed_not_executed_allows_safe_retry(tmp_path) -> None:
    database = tmp_path / "manual-not-executed-reconciliation.db"
    event_store, store = reopen_store(database)
    call = ToolCall(name="filesystem.read_file", arguments={"path": "README.md"})
    interrupted = seed_interrupted_run(
        store,
        call=call,
        replay_safe=False,
        invocation_status=ToolInvocationStatus.EXECUTING,
    )
    event_store.close()

    event_store, store = reopen_store(database)
    coordinator = RecoveryCoordinator(store, clock=lambda: NOW + timedelta(seconds=1))
    reconciled = coordinator.reconcile_tool_call(
        interrupted.run_id,
        call.id,
        resolution=ToolReconciliationResolution.NOT_EXECUTED,
        note="已核对外部系统，没有发生写入。",
    )

    invocation = store.get_tool_invocation(interrupted.run_id, call.id)
    assert reconciled.status == RunStatus.INTERRUPTED
    assert reconciled.tool_result_count == 0
    assert invocation is not None
    assert invocation.status == ToolInvocationStatus.RECONCILED_NOT_EXECUTED
    assert invocation.started_at is None
    plan = coordinator.inspect(interrupted.run_id)
    assert plan.can_resume is True
    assert plan.actions[0].kind.value == "execute"

    handler_calls: list[str] = []

    async def read_file(arguments):
        handler_calls.append(arguments["path"])
        return "重新执行后读取的内容"

    runtime, adapter = make_runtime(
        store,
        make_response(content="任务完成"),
        replay_safe=False,
        handler=read_file,
        clock=lambda: NOW + timedelta(seconds=2),
    )
    result = await runtime.resume(interrupted.run_id)

    updated_invocation = store.get_tool_invocation(interrupted.run_id, call.id)
    events = event_store.list_events(interrupted.run_id)
    reconciled_events = [
        event for event in events if event.type == RuntimeEventType.TOOL_CALL_RECONCILED
    ]
    assert result.state.status == RunStatus.COMPLETED
    assert result.state.tool_result_count == 1
    assert updated_invocation is not None
    assert updated_invocation.status == ToolInvocationStatus.SUCCEEDED
    assert handler_calls == ["README.md"]
    assert len(reconciled_events) == 1
    assert isinstance(reconciled_events[0].data, ToolCallReconciledData)
    assert reconciled_events[0].data.resolution == "not_executed"
    assert sum(event.type == RuntimeEventType.TOOL_CALL_STARTED for event in events) == 2
    assert adapter.requests[0][-1].content == "重新执行后读取的内容"
    event_store.close()


@pytest.mark.asyncio
async def test_manual_reconciliation_records_confirmed_result_without_reexecution(
    tmp_path,
) -> None:
    database = tmp_path / "manual-result-reconciliation.db"
    event_store, store = reopen_store(database)
    call = ToolCall(name="filesystem.read_file", arguments={"path": "README.md"})
    interrupted = seed_interrupted_run(
        store,
        call=call,
        replay_safe=False,
        invocation_status=ToolInvocationStatus.EXECUTING,
    )
    event_store.close()

    event_store, store = reopen_store(database)
    coordinator = RecoveryCoordinator(store, clock=lambda: NOW + timedelta(seconds=1))
    external_result = ToolResult(
        tool_call_id=call.id,
        name=call.name,
        content="人工核实：外部操作已经成功，结果已存在。",
    )
    reconciled = coordinator.reconcile_tool_call(
        interrupted.run_id,
        call.id,
        resolution=ToolReconciliationResolution.SUCCEEDED,
        result=external_result,
        note="通过外部系统状态确认操作已经完成。",
    )

    invocation = store.get_tool_invocation(interrupted.run_id, call.id)
    messages = store.list_messages(SESSION_ID, run_id=interrupted.run_id)
    assert reconciled.status == RunStatus.INTERRUPTED
    assert reconciled.tool_result_count == 1
    assert invocation is not None
    assert invocation.status == ToolInvocationStatus.SUCCEEDED
    assert invocation.result == external_result
    assert messages[-1].message.role == MessageRole.TOOL
    assert messages[-1].message.content == external_result.content
    plan = coordinator.inspect(interrupted.run_id)
    assert plan.can_resume is True
    assert plan.actions[0].kind.value == "reuse_result"

    handler_calls: list[str] = []

    async def read_file(arguments):
        handler_calls.append(arguments["path"])
        return "不应重复执行"

    runtime, adapter = make_runtime(
        store,
        make_response(content="已根据核对结果继续完成"),
        replay_safe=False,
        handler=read_file,
        clock=lambda: NOW + timedelta(seconds=2),
    )
    result = await runtime.resume(interrupted.run_id)

    events = event_store.list_events(interrupted.run_id)
    reconciled_events = [
        event for event in events if event.type == RuntimeEventType.TOOL_CALL_RECONCILED
    ]
    assert result.state.status == RunStatus.COMPLETED
    assert result.state.tool_result_count == 1
    assert handler_calls == []
    assert len(reconciled_events) == 1
    assert reconciled_events[0].data.resolution == "succeeded"
    assert reconciled_events[0].data.result_message_id == messages[-1].message.id
    assert adapter.requests[0][-1].content == external_result.content
    assert sum(event.type == RuntimeEventType.TOOL_CALL_COMPLETED for event in events) == 0
    event_store.close()


@pytest.mark.asyncio
async def test_manual_reconciliation_can_record_confirmed_failure(tmp_path) -> None:
    database = tmp_path / "manual-failed-reconciliation.db"
    event_store, store = reopen_store(database)
    call = ToolCall(name="filesystem.read_file", arguments={"path": "README.md"})
    interrupted = seed_interrupted_run(
        store,
        call=call,
        replay_safe=False,
        invocation_status=ToolInvocationStatus.EXECUTING,
    )
    event_store.close()

    event_store, store = reopen_store(database)
    coordinator = RecoveryCoordinator(store, clock=lambda: NOW + timedelta(seconds=1))
    failed_result = ToolResult(
        tool_call_id=call.id,
        name=call.name,
        error=ToolError(code="external_operation_failed", message="外部系统确认操作失败"),
    )
    reconciled = coordinator.reconcile_tool_call(
        interrupted.run_id,
        call.id,
        resolution=ToolReconciliationResolution.FAILED,
        result=failed_result,
    )

    invocation = store.get_tool_invocation(interrupted.run_id, call.id)
    assert reconciled.tool_result_count == 1
    assert invocation is not None
    assert invocation.status == ToolInvocationStatus.FAILED
    assert invocation.result == failed_result
    assert coordinator.inspect(interrupted.run_id).can_resume is True
    event_store.close()


@pytest.mark.asyncio
async def test_manual_reconciliation_rejects_mismatched_or_unsafe_results(tmp_path) -> None:
    database = tmp_path / "manual-invalid-reconciliation.db"
    event_store, store = reopen_store(database)
    call = ToolCall(name="filesystem.read_file", arguments={"path": "README.md"})
    interrupted = seed_interrupted_run(
        store,
        call=call,
        replay_safe=False,
        invocation_status=ToolInvocationStatus.EXECUTING,
    )
    wrong_result = ToolResult(
        tool_call_id=UUID("00000000-0000-0000-0000-000000000099"),
        name=call.name,
        content="不匹配的结果",
    )

    coordinator = RecoveryCoordinator(store, clock=lambda: NOW + timedelta(seconds=1))
    with pytest.raises(ValueError, match="必须匹配"):
        coordinator.reconcile_tool_call(
            interrupted.run_id,
            call.id,
            resolution=ToolReconciliationResolution.SUCCEEDED,
            result=wrong_result,
        )
    with pytest.raises(ValueError, match="必须提供 ToolResult"):
        coordinator.reconcile_tool_call(
            interrupted.run_id,
            call.id,
            resolution=ToolReconciliationResolution.SUCCEEDED,
        )

    invocation = store.get_tool_invocation(interrupted.run_id, call.id)
    assert invocation is not None
    assert invocation.status == ToolInvocationStatus.EXECUTING
    assert store.get_run(interrupted.run_id).revision == interrupted.revision
    assert event_store.list_events(interrupted.run_id)[-1].type == RuntimeEventType.RUN_INTERRUPTED
    event_store.close()


@pytest.mark.asyncio
async def test_manual_reconciliation_rolls_back_result_and_event_together(
    tmp_path,
    monkeypatch,
) -> None:
    database = tmp_path / "manual-reconciliation-rollback.db"
    event_store, store = reopen_store(database)
    call = ToolCall(name="filesystem.read_file", arguments={"path": "README.md"})
    interrupted = seed_interrupted_run(
        store,
        call=call,
        replay_safe=False,
        invocation_status=ToolInvocationStatus.EXECUTING,
    )
    append_events = event_store.append_many_in_transaction

    def fail_reconciliation_event(connection, drafts):
        items = tuple(drafts)
        if any(item.type == RuntimeEventType.TOOL_CALL_RECONCILED for item in items):
            raise RuntimeError("模拟人工对账事务提交失败")
        return append_events(connection, items)

    monkeypatch.setattr(event_store, "append_many_in_transaction", fail_reconciliation_event)
    coordinator = RecoveryCoordinator(store, clock=lambda: NOW + timedelta(seconds=1))
    result = ToolResult(
        tool_call_id=call.id,
        name=call.name,
        content="不应留下的人工补录结果",
    )

    with pytest.raises(RuntimeError, match="模拟人工对账事务提交失败"):
        coordinator.reconcile_tool_call(
            interrupted.run_id,
            call.id,
            resolution=ToolReconciliationResolution.SUCCEEDED,
            result=result,
        )

    stored_state = store.get_run(interrupted.run_id)
    invocation = store.get_tool_invocation(interrupted.run_id, call.id)
    messages = store.list_messages(SESSION_ID, run_id=interrupted.run_id)
    assert stored_state == interrupted
    assert invocation is not None
    assert invocation.status == ToolInvocationStatus.EXECUTING
    assert [item.message.role for item in messages] == [MessageRole.USER, MessageRole.ASSISTANT]
    assert event_store.list_events(interrupted.run_id)[-1].type == RuntimeEventType.RUN_INTERRUPTED
    event_store.close()


@pytest.mark.asyncio
async def test_resume_blocks_replay_when_current_tool_policy_changed(tmp_path) -> None:
    database = tmp_path / "replay-policy-recovery.db"
    event_store, store = reopen_store(database)
    call = ToolCall(name="filesystem.read_file", arguments={"path": "README.md"})
    interrupted = seed_interrupted_run(
        store,
        call=call,
        replay_safe=True,
        invocation_status=ToolInvocationStatus.EXECUTING,
    )
    event_store.close()

    event_store, store = reopen_store(database)
    handler_calls: list[str] = []

    async def read_file(arguments):
        handler_calls.append(arguments["path"])
        return "不应执行"

    runtime, _ = make_runtime(
        store,
        make_response(content="不应请求模型"),
        replay_safe=False,
        handler=read_file,
    )
    with pytest.raises(RecoveryBlockedError) as error:
        await runtime.resume(interrupted.run_id)

    assert any(issue.code == "replay_policy_changed" for issue in error.value.plan.issues)
    assert store.get_run(interrupted.run_id).status == RunStatus.INTERRUPTED
    assert handler_calls == []
    event_store.close()


@pytest.mark.asyncio
async def test_final_answer_commit_rolls_back_as_one_unit_and_recovers_after_restart(
    tmp_path,
    monkeypatch,
) -> None:
    database = tmp_path / "final-answer-rollback.db"
    event_store, store = reopen_store(database)
    state = make_state(max_runtime_seconds=24 * 60 * 60)
    runtime, first_adapter = make_runtime(
        store,
        make_response(content="第一次生成但事务回滚的回答"),
        replay_safe=False,
        handler=None,
        worker_lease_seconds=1.0,
        heartbeat_interval_seconds=0.1,
    )

    append_events = event_store.append_many_in_transaction

    def fail_before_event_insert(connection, drafts):
        items = tuple(drafts)
        if any(item.type == RuntimeEventType.RUN_COMPLETED for item in items):
            # 此时 commit_run_update 已执行消息和状态 SQL；
            # 抛错应使整个 SQLite 事务回滚，而不留下部分完成记录。
            raise RuntimeError("模拟最终回答提交期间进程崩溃")
        return append_events(connection, items)

    monkeypatch.setattr(event_store, "append_many_in_transaction", fail_before_event_insert)

    user_message = Message(role=MessageRole.USER, content="请给出最终回答", created_at=NOW)
    with pytest.raises(RuntimeError, match="模拟最终回答提交期间进程崩溃"):
        await runtime.run(state, (user_message,))

    stored = store.get_run(state.run_id)
    assert stored is not None
    assert stored.status == RunStatus.RUNNING
    messages = store.list_messages(SESSION_ID, limit=100)
    assert [item.message.role for item in messages] == [MessageRole.USER]
    assert not any(
        event.type == RuntimeEventType.RUN_COMPLETED
        for event in event_store.list_events(state.run_id)
    )
    assert len(first_adapter.requests) == 1

    # 等待原 Worker/Run 租约真实过期，再模拟回收器发现失联任务。
    # 使用一秒租约避免依赖未来时间戳绕过数据库中的有效租约校验。
    await asyncio.sleep(1.2)
    interrupted = store.reap_expired_runs()
    assert len(interrupted) == 1
    assert interrupted[0].status == RunStatus.INTERRUPTED
    recovered_at = interrupted[0].updated_at
    event_store.close()

    event_store, store = reopen_store(database)
    recovery_runtime, recovery_adapter = make_runtime(
        store,
        make_response(content="恢复后重新生成的最终回答"),
        replay_safe=False,
        handler=None,
        clock=lambda: recovered_at + timedelta(seconds=1),
    )
    result = await recovery_runtime.resume(state.run_id)

    assert result.state.status == RunStatus.COMPLETED
    assert result.final_message is not None
    assert result.final_message.content == "恢复后重新生成的最终回答"
    persisted = store.list_messages(SESSION_ID, limit=100)
    final_messages = [
        item.message
        for item in persisted
        if item.message.role == MessageRole.ASSISTANT
    ]
    assert len(final_messages) == 1
    assert final_messages[0].content == "恢复后重新生成的最终回答"
    assert len(recovery_adapter.requests) == 1
    assert sum(
        event.type == RuntimeEventType.RUN_COMPLETED
        for event in event_store.list_events(state.run_id)
    ) == 1
    event_store.close()


@pytest.mark.asyncio
async def test_process_crash_after_final_commit_keeps_completed_answer_after_restart(
    tmp_path,
    monkeypatch,
) -> None:
    database = tmp_path / "final-answer-after-commit-crash.db"
    event_store, store = reopen_store(database)
    state = make_state()
    runtime, adapter = make_runtime(
        store,
        make_response(content="已经提交的最终回答"),
        replay_safe=False,
        handler=None,
    )
    commit_run_update = store.commit_run_update

    def commit_then_crash(next_state, **kwargs):
        committed = commit_run_update(next_state, **kwargs)
        if next_state.status == RunStatus.COMPLETED:
            # 模拟 SQLite commit 已成功，但进程在收到返回值前立即退出。
            raise RuntimeError("模拟最终事务提交后进程崩溃")
        return committed

    monkeypatch.setattr(store, "commit_run_update", commit_then_crash)
    user_message = Message(role=MessageRole.USER, content="请完成任务", created_at=NOW)

    with pytest.raises(RuntimeError, match="模拟最终事务提交后进程崩溃"):
        await runtime.run(state, (user_message,))

    event_store.close()
    event_store, store = reopen_store(database)
    persisted = store.get_run(state.run_id)
    assert persisted is not None
    assert persisted.status == RunStatus.COMPLETED
    messages = store.list_messages(SESSION_ID, limit=100)
    final_messages = [
        item.message
        for item in messages
        if item.message.role == MessageRole.ASSISTANT
    ]
    assert len(final_messages) == 1
    assert final_messages[0].content == "已经提交的最终回答"
    completed_events = [
        event
        for event in event_store.list_events(state.run_id)
        if event.type == RuntimeEventType.RUN_COMPLETED
    ]
    assert len(completed_events) == 1
    assert len(adapter.requests) == 1
    event_store.close()
