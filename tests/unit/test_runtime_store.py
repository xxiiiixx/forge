"""SQLiteRuntimeStore 的状态并发、消息顺序和原子事务测试。"""

import sqlite3
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest

from forge.events import (
    RunStartedData,
    RuntimeEventType,
    ToolCallStartedData,
)
from forge.models import (
    Message,
    MessageRole,
    RunBudget,
    RunState,
    RunStatus,
)
from forge.persistence import (
    EventConflictError,
    MessageConflictError,
    MessageSequenceConflictError,
    RunConflictError,
    RunNotFoundError,
    RuntimeEventDraft,
    RuntimeStoreError,
    SQLiteEventStore,
    SQLiteRuntimeStore,
)

CREATED = datetime(2026, 12, 13, 10, 0, tzinfo=UTC)
STARTED = CREATED + timedelta(seconds=1)
SESSION_ID = UUID("00000000-0000-0000-0000-000000000001")


@pytest.fixture
def runtime_stores(tmp_path):
    """创建共享文件数据库的事件仓储和运行仓储。"""
    event_store = SQLiteEventStore(tmp_path / "forge-runtime.db")
    runtime_store = SQLiteRuntimeStore(event_store)
    yield runtime_store, event_store
    event_store.close()


def make_state(
    *,
    run_id: UUID | None = None,
    session_id: UUID = SESSION_ID,
    budget: RunBudget | None = None,
) -> RunState:
    """创建可重复使用的初始 queued 运行状态。"""
    return RunState(
        run_id=run_id or uuid4(),
        session_id=session_id,
        budget=budget
        or RunBudget(
            max_model_steps=5,
            max_runtime_seconds=60,
            max_tool_calls=10,
            max_concurrent_tools=2,
            max_tool_output_bytes=1024,
        ),
        created_at=CREATED,
        updated_at=CREATED,
    )


def make_message(content: str = "执行任务", *, message_id: UUID | None = None) -> Message:
    """创建带有可选固定 ID 的用户消息。"""
    return Message(
        id=message_id or uuid4(),
        role=MessageRole.USER,
        content=content,
        created_at=CREATED,
    )


def run_started_event(state: RunState, *, revision: int | None = None) -> RuntimeEventDraft:
    """构造与运行状态 revision 对应的开始事件。"""
    started_state = (
        state.transition(RunStatus.RUNNING, at=STARTED)
        if state.status == RunStatus.QUEUED
        else state
    )
    return RuntimeEventDraft(
        run_id=state.run_id,
        session_id=state.session_id,
        type=RuntimeEventType.RUN_STARTED,
        state_revision=revision if revision is not None else started_state.revision,
        data=RunStartedData(started_at=started_state.started_at),
        created_at=STARTED,
    )


def test_create_and_load_run(runtime_stores) -> None:
    store, _ = runtime_stores
    state = make_state()

    assert store.create_run(state) == state
    assert store.get_run(state.run_id) == state


def test_create_run_is_idempotent_for_identical_initial_snapshot(runtime_stores) -> None:
    store, _ = runtime_stores
    state = make_state()

    store.create_run(state)

    assert store.create_run(state) == state


def test_create_run_rejects_same_id_with_different_snapshot(runtime_stores) -> None:
    store, _ = runtime_stores
    state = make_state()
    store.create_run(state)
    changed = state.model_copy(
        update={
            "budget": RunBudget(
                max_model_steps=9,
                max_runtime_seconds=60,
                max_tool_calls=10,
                max_concurrent_tools=2,
                max_tool_output_bytes=1024,
            )
        }
    )

    with pytest.raises(RunConflictError):
        store.create_run(changed)


@pytest.mark.parametrize(
    ("status", "revision"),
    [
        (RunStatus.RUNNING, 0),
        (RunStatus.QUEUED, 1),
    ],
)
def test_create_run_requires_queued_revision_zero(
    runtime_stores,
    status: RunStatus,
    revision: int,
) -> None:
    store, _ = runtime_stores
    state = make_state().model_copy(update={"status": status, "revision": revision})

    with pytest.raises(ValueError, match="queued 状态且 revision 为 0"):
        store.create_run(state)


def test_get_run_returns_none_for_unknown_id(runtime_stores) -> None:
    store, _ = runtime_stores

    assert store.get_run(uuid4()) is None


def test_save_run_uses_revision_compare_and_swap(runtime_stores) -> None:
    store, _ = runtime_stores
    state = make_state()
    store.create_run(state)
    running = state.transition(RunStatus.RUNNING, at=STARTED)

    saved = store.save_run(running, expected_revision=0)

    assert saved == running
    assert store.get_run(state.run_id) == running


def test_save_run_rejects_stale_revision(runtime_stores) -> None:
    store, _ = runtime_stores
    state = make_state()
    store.create_run(state)
    running = state.transition(RunStatus.RUNNING, at=STARTED)
    store.save_run(running, expected_revision=0)
    stale_snapshot = state.transition(
        RunStatus.RUNNING,
        at=STARTED + timedelta(milliseconds=1),
    )

    with pytest.raises(RunConflictError, match="revision 冲突"):
        store.save_run(stale_snapshot, expected_revision=0)


def test_save_run_rejects_unknown_run(runtime_stores) -> None:
    store, _ = runtime_stores
    state = make_state().transition(RunStatus.RUNNING, at=STARTED)

    with pytest.raises(RunNotFoundError):
        store.save_run(state, expected_revision=0)


def test_save_run_rejects_cursor_beyond_persisted_messages(runtime_stores) -> None:
    store, _ = runtime_stores
    state = make_state()
    store.create_run(state)
    running = state.transition(RunStatus.RUNNING, at=STARTED)
    advanced = running.model_copy(update={"message_cursor": 1})

    with pytest.raises(RuntimeStoreError, match="不存在的消息"):
        store.save_run(advanced, expected_revision=0)


def test_append_message_assigns_session_sequence(runtime_stores) -> None:
    store, _ = runtime_stores
    state = make_state()
    store.create_run(state)
    message = make_message()

    stored = store.append_message(
        state.session_id,
        state.run_id,
        message,
        expected_session_sequence=0,
    )

    assert stored.sequence == 1
    assert stored.message == message
    assert store.get_message(message.id) == stored


def test_message_sequence_is_shared_by_runs_in_the_same_session(runtime_stores) -> None:
    store, _ = runtime_stores
    first_run = make_state()
    second_run = make_state()
    store.create_run(first_run)
    store.create_run(second_run)

    first = store.append_message(first_run.session_id, first_run.run_id, make_message())
    second = store.append_message(second_run.session_id, second_run.run_id, make_message())

    assert (first.sequence, second.sequence) == (1, 2)
    assert [item.sequence for item in store.list_messages(SESSION_ID)] == [1, 2]


def test_append_message_retry_is_idempotent_even_with_original_cursor(runtime_stores) -> None:
    store, _ = runtime_stores
    state = make_state()
    store.create_run(state)
    message = make_message()

    first = store.append_message(
        state.session_id,
        state.run_id,
        message,
        expected_session_sequence=0,
    )
    retry = store.append_message(
        state.session_id,
        state.run_id,
        message,
        expected_session_sequence=0,
    )

    assert retry == first
    assert store.latest_message_sequence(state.session_id) == 1


def test_append_message_rejects_stale_session_sequence(runtime_stores) -> None:
    store, _ = runtime_stores
    state = make_state()
    store.create_run(state)
    store.append_message(state.session_id, state.run_id, make_message())

    with pytest.raises(MessageSequenceConflictError):
        store.append_message(
            state.session_id,
            state.run_id,
            make_message("新消息"),
            expected_session_sequence=0,
        )


def test_append_message_rejects_message_id_with_different_content(runtime_stores) -> None:
    store, _ = runtime_stores
    state = make_state()
    store.create_run(state)
    original = make_message("原始内容")
    store.append_message(state.session_id, state.run_id, original)
    changed = make_message("修改内容", message_id=original.id)

    with pytest.raises(MessageConflictError):
        store.append_message(state.session_id, state.run_id, changed)


def test_append_message_rejects_wrong_run_session_pair(runtime_stores) -> None:
    store, _ = runtime_stores
    state = make_state()
    store.create_run(state)

    with pytest.raises(RunConflictError, match="所属会话一致"):
        store.append_message(uuid4(), state.run_id, make_message())


def test_append_message_requires_existing_run(runtime_stores) -> None:
    store, _ = runtime_stores

    with pytest.raises(RunNotFoundError):
        store.append_message(SESSION_ID, uuid4(), make_message())


def test_list_messages_supports_cursor_and_run_filter(runtime_stores) -> None:
    store, _ = runtime_stores
    first_run = make_state()
    second_run = make_state()
    store.create_run(first_run)
    store.create_run(second_run)
    store.append_message(first_run.session_id, first_run.run_id, make_message("第一条"))
    store.append_message(second_run.session_id, second_run.run_id, make_message("第二条"))
    store.append_message(first_run.session_id, first_run.run_id, make_message("第三条"))

    after_first = store.list_messages(SESSION_ID, after_sequence=1)
    first_run_only = store.list_messages(SESSION_ID, run_id=first_run.run_id)

    assert [item.sequence for item in after_first] == [2, 3]
    assert [item.message.content for item in first_run_only] == ["第一条", "第三条"]


def test_commit_run_update_atomically_saves_state_message_and_event(runtime_stores) -> None:
    store, event_store = runtime_stores
    queued = make_state()
    store.create_run(queued)
    running = queued.transition(RunStatus.RUNNING, at=STARTED)
    message = make_message("用户任务")
    event = run_started_event(running)

    committed, stored_messages, stored_events = store.commit_run_update(
        running,
        expected_revision=0,
        messages=(message,),
        events=(event,),
        expected_session_sequence=0,
    )

    assert committed.revision == 1
    assert committed.status == RunStatus.RUNNING
    assert committed.message_cursor == stored_messages[0].sequence == 1
    assert store.get_run(queued.run_id) == committed
    assert stored_messages[0].message == message
    assert stored_events[0].type == RuntimeEventType.RUN_STARTED
    assert event_store.latest_sequence(queued.run_id) == 1


def test_commit_run_update_rolls_back_state_and_messages_on_event_conflict(
    runtime_stores,
) -> None:
    store, event_store = runtime_stores
    queued = make_state()
    store.create_run(queued)
    running = queued.transition(RunStatus.RUNNING, at=STARTED)
    event_id = uuid4()
    first_event = RuntimeEventDraft(
        event_id=event_id,
        run_id=queued.run_id,
        session_id=queued.session_id,
        type=RuntimeEventType.TOOL_CALL_STARTED,
        data=ToolCallStartedData(tool_call_id=uuid4(), name="read.file"),
        created_at=STARTED,
    )
    conflicting_event = RuntimeEventDraft(
        event_id=event_id,
        run_id=queued.run_id,
        session_id=queued.session_id,
        type=RuntimeEventType.TOOL_CALL_STARTED,
        data=ToolCallStartedData(tool_call_id=uuid4(), name="write.file"),
        created_at=STARTED,
    )

    with pytest.raises(EventConflictError):
        store.commit_run_update(
            running,
            expected_revision=0,
            messages=(make_message(),),
            events=(first_event, conflicting_event),
            expected_session_sequence=0,
        )

    assert store.get_run(queued.run_id) == queued
    assert store.list_messages(queued.session_id) == ()
    assert event_store.latest_sequence(queued.run_id) == 0


def test_commit_run_update_rejects_stale_revision_before_appending_messages(
    runtime_stores,
) -> None:
    store, _ = runtime_stores
    queued = make_state()
    store.create_run(queued)
    running = queued.transition(RunStatus.RUNNING, at=STARTED)
    store.save_run(running, expected_revision=0)
    with pytest.raises(RunConflictError):
        store.commit_run_update(
            running,
            expected_revision=0,
            messages=(make_message(),),
        )

    assert store.list_messages(queued.session_id) == ()


def test_commit_run_update_rejects_event_from_another_run(runtime_stores) -> None:
    store, _ = runtime_stores
    queued = make_state()
    store.create_run(queued)
    running = queued.transition(RunStatus.RUNNING, at=STARTED)
    other = make_state()

    event = RuntimeEventDraft(
        run_id=other.run_id,
        session_id=other.session_id,
        type=RuntimeEventType.TOOL_CALL_STARTED,
        data=ToolCallStartedData(tool_call_id=uuid4(), name="read.file"),
    )

    with pytest.raises(ValueError, match="必须属于"):
        store.commit_run_update(
            running,
            expected_revision=0,
            events=(event,),
        )


def test_commit_run_update_rejects_event_with_wrong_state_revision(runtime_stores) -> None:
    store, _ = runtime_stores
    queued = make_state()
    store.create_run(queued)
    running = queued.transition(RunStatus.RUNNING, at=STARTED)
    event = run_started_event(running, revision=99)

    with pytest.raises(ValueError, match="state_revision"):
        store.commit_run_update(
            running,
            expected_revision=0,
            events=(event,),
        )


def test_commit_run_update_advances_cursor_to_persisted_message(runtime_stores) -> None:
    store, _ = runtime_stores
    queued = make_state()
    store.create_run(queued)
    running = queued.transition(RunStatus.RUNNING, at=STARTED)
    message = make_message("同一条消息")
    committed, stored, _ = store.commit_run_update(
        running,
        expected_revision=0,
        messages=(message,),
        expected_session_sequence=0,
    )

    assert stored[0].sequence == 1
    assert committed.message_cursor == 1
    assert store.latest_message_sequence(queued.session_id) == 1


def test_runtime_store_reopens_existing_database(tmp_path) -> None:
    database = tmp_path / "reopen.db"
    event_store = SQLiteEventStore(database)
    runtime_store = SQLiteRuntimeStore(event_store)
    state = make_state()
    runtime_store.create_run(state)
    event_store.close()

    reopened_event_store = SQLiteEventStore(database)
    reopened_runtime_store = SQLiteRuntimeStore(reopened_event_store)

    assert reopened_runtime_store.get_run(state.run_id) == state
    reopened_event_store.close()


def make_tool_call(name: str = "filesystem.write_file"):
    """创建用于执行日志测试的固定工具调用。"""
    from forge.models import ToolCall

    return ToolCall(name=name, arguments={"path": "README.md", "content": "updated"})


def test_prepare_tool_executions_is_idempotent(runtime_stores) -> None:
    store, _ = runtime_stores
    queued = make_state()
    store.create_run(queued)
    running = queued.transition(RunStatus.RUNNING, at=STARTED)
    store.save_run(running, expected_revision=0)
    call = make_tool_call()

    first = store.prepare_tool_executions(queued.run_id, [call])
    retry = store.prepare_tool_executions(queued.run_id, [call])

    assert first == retry
    assert first[0].status.value == "prepared"


def test_tool_execution_must_be_prepared_before_claim(runtime_stores) -> None:
    from forge.persistence import ToolExecutionConflictError

    store, _ = runtime_stores
    queued = make_state()
    store.create_run(queued)

    with pytest.raises(ToolExecutionConflictError):
        store.mark_tool_execution_running(queued.run_id, uuid4())


def test_tool_execution_claim_and_finish_are_durable_and_idempotent(runtime_stores) -> None:
    from forge.models import ToolResult
    from forge.persistence import ToolExecutionStatus

    store, _ = runtime_stores
    queued = make_state()
    store.create_run(queued)
    running = queued.transition(RunStatus.RUNNING, at=STARTED)
    store.save_run(running, expected_revision=0)
    call = make_tool_call()
    store.prepare_tool_executions(queued.run_id, [call])

    claimed = store.mark_tool_execution_running(queued.run_id, call.id)
    result = ToolResult(tool_call_id=call.id, name=call.name, content="ok")
    completed = store.finish_tool_execution(queued.run_id, result)

    assert claimed.status == ToolExecutionStatus.RUNNING
    assert completed.status == ToolExecutionStatus.COMPLETED
    assert store.finish_tool_execution(queued.run_id, result) == completed
    assert store.list_tool_executions(queued.run_id) == (completed,)


def test_running_tool_execution_is_never_reclaimed_or_replayed(runtime_stores) -> None:
    from forge.persistence import ToolExecutionConflictError, ToolExecutionStatus

    store, _ = runtime_stores
    queued = make_state()
    store.create_run(queued)
    running = queued.transition(RunStatus.RUNNING, at=STARTED)
    store.save_run(running, expected_revision=0)
    call = make_tool_call()
    store.prepare_tool_executions(queued.run_id, [call])
    store.mark_tool_execution_running(queued.run_id, call.id)

    with pytest.raises(ToolExecutionConflictError):
        store.mark_tool_execution_running(queued.run_id, call.id)

    unknown = store.mark_running_tool_executions_unknown(queued.run_id)

    assert len(unknown) == 1
    assert unknown[0].status == ToolExecutionStatus.UNKNOWN
    with pytest.raises(ToolExecutionConflictError):
        store.mark_tool_execution_running(queued.run_id, call.id)


def test_tool_execution_failure_is_a_known_terminal_outcome(runtime_stores) -> None:
    from forge.models import ToolError, ToolResult
    from forge.persistence import ToolExecutionStatus

    store, _ = runtime_stores
    queued = make_state()
    store.create_run(queued)
    running = queued.transition(RunStatus.RUNNING, at=STARTED)
    store.save_run(running, expected_revision=0)
    call = make_tool_call()
    store.prepare_tool_executions(queued.run_id, [call])
    store.mark_tool_execution_running(queued.run_id, call.id)
    result = ToolResult(
        tool_call_id=call.id,
        name=call.name,
        error=ToolError(code="tool_execution_failed", message="执行失败"),
    )

    record = store.finish_tool_execution(queued.run_id, result)

    assert record.status == ToolExecutionStatus.FAILED
    assert record.result == result


def test_runtime_store_migrates_existing_version_one_database(tmp_path) -> None:
    database = tmp_path / "legacy-v1.db"
    event_store = SQLiteEventStore(database)
    SQLiteRuntimeStore(event_store)
    event_store.close()

    with sqlite3.connect(database) as connection:
        connection.execute("DROP TABLE tool_executions")
        connection.execute("DELETE FROM runtime_store_schema_migrations WHERE version = 2")

    reopened_events = SQLiteEventStore(database)
    migrated_store = SQLiteRuntimeStore(reopened_events)
    queued = make_state()
    migrated_store.create_run(queued)
    running = queued.transition(RunStatus.RUNNING, at=STARTED)
    migrated_store.save_run(running, expected_revision=0)
    call = make_tool_call()

    record = migrated_store.prepare_tool_executions(queued.run_id, [call])[0]
    assert record.status.value == "prepared"
    reopened_events.close()
