"""从 SQLite 持久化快照验证 AgentRuntime 的恢复执行闭环。"""

from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID

import pytest

from forge.events import (
    RunCompletedData,
    RunInterruptedData,
    RunStartedData,
    RuntimeEventType,
    ToolCallCompletedData,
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
from forge.runtime import AgentRuntime, RecoveryBlockedError, StopController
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


def make_budget() -> RunBudget:
    return RunBudget(
        max_model_steps=5,
        max_runtime_seconds=600,
        max_tool_calls=10,
        max_concurrent_tools=1,
        max_tool_output_bytes=1024,
    )


def make_state() -> RunState:
    return RunState(
        session_id=SESSION_ID,
        budget=make_budget(),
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
):
    controller = StopController(clock=lambda: NOW)
    registry = ToolRegistry((make_tool(replay_safe=replay_safe),))
    dispatcher = ToolDispatcher(
        registry,
        {"filesystem.read_file": handler},
        authorizer=allow_all,
        stop_controller=controller,
    )
    adapter = OneResponseAdapter(response)
    runtime = AgentRuntime(
        adapter,
        dispatcher,
        stop_controller=controller,
        runtime_store=store,
        clock=lambda: NOW,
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
