"""工具调用执行日志、原子结果提交和 schema 迁移测试。"""

import json
import sqlite3
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest

from forge.events import (
    RunStartedData,
    RuntimeEventType,
    ToolCallCompletedData,
    ToolCallFailedData,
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
    EventConflictError,
    RuntimeEventDraft,
    SQLiteEventStore,
    SQLiteRuntimeStore,
    StoredToolInvocation,
    ToolInvocationConflictError,
    ToolInvocationDraft,
    ToolInvocationResultDraft,
    ToolInvocationStatus,
)

CREATED = datetime(2026, 12, 13, 10, 0, tzinfo=UTC)
STARTED = CREATED + timedelta(seconds=1)
SESSION_ID = UUID("00000000-0000-0000-0000-000000000001")


@pytest.fixture
def stores(tmp_path):
    """创建共享文件数据库，并在测试结束时关闭连接。"""
    event_store = SQLiteEventStore(tmp_path / "tool-invocations.db")
    runtime_store = SQLiteRuntimeStore(event_store)
    yield runtime_store, event_store
    event_store.close()


def make_state() -> RunState:
    """创建具有足够工具预算的 queued 运行。"""
    return RunState(
        session_id=SESSION_ID,
        budget=RunBudget(
            max_model_steps=5,
            max_runtime_seconds=60,
            max_tool_calls=10,
            max_concurrent_tools=2,
            max_tool_output_bytes=1024,
        ),
        created_at=CREATED,
        updated_at=CREATED,
    )


def make_tool_call() -> ToolCall:
    """创建带有固定参数形状的调用，便于验证参数摘要。"""
    return ToolCall(name="filesystem.write_file", arguments={"path": "a.txt", "content": "hello"})


def prepare_invocation(runtime_store: SQLiteRuntimeStore):
    """持久化用户输入、assistant 调用消息和 prepared 工具调用记录。"""
    queued = make_state()
    runtime_store.create_run(queued)
    running = queued.transition(RunStatus.RUNNING, at=STARTED)
    user_message = Message(
        role=MessageRole.USER,
        content="写入文件",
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

    call = make_tool_call()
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
    )
    return response_state, call, assistant_message


def started_event(state: RunState, call: ToolCall) -> RuntimeEventDraft:
    """构造关联当前调用和状态 revision 的 started 事件。"""
    return RuntimeEventDraft(
        run_id=state.run_id,
        session_id=state.session_id,
        type=RuntimeEventType.TOOL_CALL_STARTED,
        data=ToolCallStartedData(tool_call_id=call.id, name=call.name),
        created_at=STARTED + timedelta(seconds=2),
        state_revision=state.revision,
    )


def test_tool_invocation_is_created_as_prepared_with_assistant_message(stores) -> None:
    runtime_store, _ = stores

    state, call, assistant = prepare_invocation(runtime_store)

    stored = runtime_store.get_tool_invocation(state.run_id, call.id)

    assert isinstance(stored, StoredToolInvocation)
    assert stored.status == ToolInvocationStatus.PREPARED
    assert stored.assistant_message_id == assistant.id
    assert stored.call_index == 0
    assert stored.name == call.name
    assert stored.replay_safe is False
    assert stored.started_at is None
    assert stored.result is None
    assert state.tool_call_count == 1
    assert runtime_store.list_tool_invocations(state.run_id) == (stored,)


def test_starting_invocation_and_started_event_are_atomic(stores) -> None:
    runtime_store, event_store = stores
    state, call, _ = prepare_invocation(runtime_store)

    started = runtime_store.mark_tool_invocation_started(
        state.run_id,
        call.id,
        event=started_event(state, call),
        at=STARTED + timedelta(seconds=2),
    )

    assert started.status == ToolInvocationStatus.EXECUTING
    assert started.started_at == STARTED + timedelta(seconds=2)
    events = event_store.list_events(state.run_id)
    assert events[-1].type == RuntimeEventType.TOOL_CALL_STARTED
    assert events[-1].data.tool_call_id == call.id


def test_invocation_cannot_be_started_twice(stores) -> None:
    runtime_store, _ = stores
    state, call, _ = prepare_invocation(runtime_store)
    event = started_event(state, call)
    runtime_store.mark_tool_invocation_started(
        state.run_id,
        call.id,
        event=event,
        at=event.created_at,
    )

    with pytest.raises(ToolInvocationConflictError, match="不能从 executing 启动"):
        runtime_store.mark_tool_invocation_started(
            state.run_id,
            call.id,
            event=event.model_copy(update={"event_id": uuid4()}),
            at=event.created_at,
        )


def test_result_message_event_and_invocation_result_commit_atomically(stores) -> None:
    runtime_store, event_store = stores
    state, call, _ = prepare_invocation(runtime_store)
    runtime_store.mark_tool_invocation_started(
        state.run_id,
        call.id,
        event=started_event(state, call),
        at=STARTED + timedelta(seconds=2),
    )

    tool_message = Message(
        role=MessageRole.TOOL,
        content="写入成功",
        name=call.name,
        tool_call_id=call.id,
        created_at=STARTED + timedelta(seconds=3),
    )
    result = ToolResult(tool_call_id=call.id, name=call.name, content="写入成功")
    result_draft = ToolInvocationResultDraft(
        tool_call_id=call.id,
        result_message_id=tool_message.id,
        result=result,
        finished_at=STARTED + timedelta(seconds=3),
    )
    completed_state = state.record_tool_results(1, at=STARTED + timedelta(seconds=3))
    completed_event = RuntimeEventDraft(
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

    committed, stored_messages, stored_events = runtime_store.commit_run_update(
        completed_state,
        expected_revision=state.revision,
        messages=(tool_message,),
        events=(completed_event,),
        tool_invocation_results=(result_draft,),
        expected_session_sequence=2,
    )

    stored = runtime_store.get_tool_invocation(state.run_id, call.id)
    assert stored is not None
    assert stored.status == ToolInvocationStatus.SUCCEEDED
    assert stored.result == result
    assert stored.result_message_id == stored_messages[0].message.id == tool_message.id
    assert committed.message_cursor == 3
    assert stored_events[0].type == RuntimeEventType.TOOL_CALL_COMPLETED
    assert event_store.latest_sequence(state.run_id) == 3


def test_pre_execution_error_can_finish_prepared_invocation(stores) -> None:
    runtime_store, _ = stores
    state, call, _ = prepare_invocation(runtime_store)
    error = ToolError(code="permission_denied", message="未获得执行授权")
    result = ToolResult(tool_call_id=call.id, name=call.name, error=error)
    tool_message = Message(
        role=MessageRole.TOOL,
        content=error.message,
        name=call.name,
        tool_call_id=call.id,
        is_error=True,
        created_at=STARTED + timedelta(seconds=2),
    )
    failed_state = state.record_tool_results(1, at=STARTED + timedelta(seconds=2))
    failed_event = RuntimeEventDraft(
        run_id=state.run_id,
        session_id=state.session_id,
        type=RuntimeEventType.TOOL_CALL_FAILED,
        data=ToolCallFailedData(
            tool_call_id=call.id,
            name=call.name,
            error_code=error.code,
            message=error.message,
        ),
        created_at=STARTED + timedelta(seconds=2),
    )

    runtime_store.commit_run_update(
        failed_state,
        expected_revision=state.revision,
        messages=(tool_message,),
        events=(failed_event,),
        tool_invocation_results=(
            ToolInvocationResultDraft(
                tool_call_id=call.id,
                result_message_id=tool_message.id,
                result=result,
                finished_at=STARTED + timedelta(seconds=2),
            ),
        ),
        expected_session_sequence=2,
    )

    stored = runtime_store.get_tool_invocation(state.run_id, call.id)
    assert stored is not None
    assert stored.status == ToolInvocationStatus.FAILED
    assert stored.started_at is None
    assert stored.result.error.code == "permission_denied"


def test_invocation_argument_digest_must_match_persisted_assistant_message(stores) -> None:
    runtime_store, _ = stores
    queued = make_state()
    runtime_store.create_run(queued)
    running = queued.transition(RunStatus.RUNNING, at=STARTED)
    running, _, _ = runtime_store.commit_run_update(
        running,
        expected_revision=0,
    )
    call = make_tool_call()
    assistant = Message(
        role=MessageRole.ASSISTANT,
        content=None,
        tool_calls=(call,),
        created_at=STARTED,
    )
    response_state = running.record_model_step(None, tool_call_count=1, at=STARTED)
    draft = ToolInvocationDraft.from_call(
        call,
        assistant_message_id=assistant.id,
        call_index=0,
        replay_safe=False,
        created_at=STARTED,
    ).model_copy(update={"arguments_sha256": "0" * 64})

    with pytest.raises(ToolInvocationConflictError, match="参数不一致"):
        runtime_store.commit_run_update(
            response_state,
            expected_revision=running.revision,
            messages=(assistant,),
            tool_invocations=(draft,),
            expected_session_sequence=0,
        )

    assert runtime_store.get_run(queued.run_id) == running
    assert runtime_store.list_messages(queued.session_id, run_id=queued.run_id) == ()
    assert runtime_store.list_tool_invocations(queued.run_id) == ()


def test_failed_result_commit_rolls_back_message_and_invocation_update(stores) -> None:
    runtime_store, event_store = stores
    state, call, _ = prepare_invocation(runtime_store)
    runtime_store.mark_tool_invocation_started(
        state.run_id,
        call.id,
        event=started_event(state, call),
        at=STARTED + timedelta(seconds=2),
    )

    tool_message = Message(
        role=MessageRole.TOOL,
        content="写入成功",
        name=call.name,
        tool_call_id=call.id,
        created_at=STARTED + timedelta(seconds=3),
    )
    result = ToolResult(tool_call_id=call.id, name=call.name, content="写入成功")
    result_draft = ToolInvocationResultDraft(
        tool_call_id=call.id,
        result_message_id=tool_message.id,
        result=result,
        finished_at=STARTED + timedelta(seconds=3),
    )
    event_id = uuid4()
    first_event = RuntimeEventDraft(
        event_id=event_id,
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
    conflicting_event = RuntimeEventDraft(
        event_id=event_id,
        run_id=state.run_id,
        session_id=state.session_id,
        type=RuntimeEventType.TOOL_CALL_FAILED,
        data=ToolCallFailedData(
            tool_call_id=call.id,
            name=call.name,
            error_code="tool_failed",
            message="执行失败",
        ),
        created_at=STARTED + timedelta(seconds=3),
    )
    next_state = state.record_tool_results(1, at=STARTED + timedelta(seconds=3))

    with pytest.raises(EventConflictError):
        runtime_store.commit_run_update(
            next_state,
            expected_revision=state.revision,
            messages=(tool_message,),
            events=(first_event, conflicting_event),
            tool_invocation_results=(result_draft,),
            expected_session_sequence=2,
        )

    stored = runtime_store.get_tool_invocation(state.run_id, call.id)
    assert stored is not None
    assert stored.status == ToolInvocationStatus.EXECUTING
    assert stored.result is None
    assert runtime_store.get_message(tool_message.id) is None
    assert runtime_store.get_run(state.run_id) == state
    assert event_store.latest_sequence(state.run_id) == 2


def test_runtime_store_migrates_existing_schema_version_one(tmp_path) -> None:
    database = tmp_path / "runtime-v1.db"
    first_event_store = SQLiteEventStore(database)
    first_runtime_store = SQLiteRuntimeStore(first_event_store)
    state = make_state()
    first_runtime_store.create_run(state)

    legacy_payload = json.loads(state.model_dump_json())
    legacy_payload.pop("tool_result_count")
    with first_event_store.transaction() as connection:
        connection.execute(
            "UPDATE runtime_runs SET payload_json = ? WHERE run_id = ?",
            (json.dumps(legacy_payload), str(state.run_id)),
        )
        connection.execute("DROP TABLE tool_approvals")
        connection.execute("DROP TABLE tool_invocations")
        connection.execute("DROP TABLE runtime_run_leases")
        connection.execute("DROP TABLE runtime_workers")
        connection.execute(
            "DELETE FROM runtime_store_schema_migrations WHERE version >= 2"
        )
    first_event_store.close()

    reopened_event_store = SQLiteEventStore(database)
    reopened_runtime_store = SQLiteRuntimeStore(reopened_event_store)
    migrated = reopened_runtime_store.get_run(state.run_id)

    assert migrated == state
    with reopened_event_store.transaction() as connection:
        row = connection.execute(
            """
            SELECT MAX(version) AS version
            FROM runtime_store_schema_migrations
            """
        ).fetchone()
    assert row["version"] == 5
    reopened_event_store.close()


def test_start_event_conflict_rolls_back_executing_transition(stores) -> None:
    runtime_store, event_store = stores
    state, call, _ = prepare_invocation(runtime_store)
    existing_event = event_store.list_events(state.run_id)[0]
    conflicting_event = RuntimeEventDraft(
        event_id=existing_event.event_id,
        run_id=state.run_id,
        session_id=state.session_id,
        type=RuntimeEventType.TOOL_CALL_STARTED,
        data=ToolCallStartedData(tool_call_id=call.id, name=call.name),
        created_at=STARTED + timedelta(seconds=2),
        state_revision=state.revision,
    )

    with pytest.raises(EventConflictError):
        runtime_store.mark_tool_invocation_started(
            state.run_id,
            call.id,
            event=conflicting_event,
            at=conflicting_event.created_at,
        )

    invocation = runtime_store.get_tool_invocation(state.run_id, call.id)
    assert invocation is not None
    assert invocation.status == ToolInvocationStatus.PREPARED
    assert event_store.latest_sequence(state.run_id) == 1


def test_success_result_cannot_be_committed_before_execution_started(stores) -> None:
    runtime_store, _ = stores
    state, call, _ = prepare_invocation(runtime_store)
    result = ToolResult(tool_call_id=call.id, name=call.name, content="写入成功")
    tool_message = Message(
        role=MessageRole.TOOL,
        content="写入成功",
        name=call.name,
        tool_call_id=call.id,
        created_at=STARTED + timedelta(seconds=2),
    )
    next_state = state.record_tool_results(1, at=STARTED + timedelta(seconds=2))

    with pytest.raises(ToolInvocationConflictError, match="必须来自已进入 executing"):
        runtime_store.commit_run_update(
            next_state,
            expected_revision=state.revision,
            messages=(tool_message,),
            tool_invocation_results=(
                ToolInvocationResultDraft(
                    tool_call_id=call.id,
                    result_message_id=tool_message.id,
                    result=result,
                    finished_at=STARTED + timedelta(seconds=2),
                ),
            ),
            expected_session_sequence=2,
        )

    invocation = runtime_store.get_tool_invocation(state.run_id, call.id)
    assert invocation is not None
    assert invocation.status == ToolInvocationStatus.PREPARED
    assert runtime_store.get_message(tool_message.id) is None
    assert runtime_store.get_run(state.run_id) == state

def test_runtime_store_v4_migration_preserves_existing_tool_invocations(tmp_path) -> None:
    database = tmp_path / "runtime-v3.db"
    event_store = SQLiteEventStore(database)
    runtime_store = SQLiteRuntimeStore(event_store)
    state, call, _ = prepare_invocation(runtime_store)
    original = runtime_store.get_tool_invocation(state.run_id, call.id)
    assert original is not None
    event_store.close()

    # 删除 v5 审批表，并将调用表降为真实 v3 约束，模拟旧版 SQLite 数据库。
    with sqlite3.connect(database) as connection:
        connection.execute("DROP TABLE tool_approvals")
        connection.execute("ALTER TABLE tool_invocations RENAME TO tool_invocations_v4")
        connection.execute(
            """
            CREATE TABLE tool_invocations (
                run_id TEXT NOT NULL,
                tool_call_id TEXT NOT NULL,
                assistant_message_id TEXT NOT NULL,
                call_index INTEGER NOT NULL CHECK (call_index >= 0),
                name TEXT NOT NULL,
                arguments_sha256 TEXT NOT NULL CHECK (length(arguments_sha256) = 64),
                replay_safe INTEGER NOT NULL CHECK (replay_safe IN (0, 1)),
                status TEXT NOT NULL CHECK (
                    status IN ('prepared', 'executing', 'succeeded', 'failed')
                ),
                created_at TEXT NOT NULL,
                started_at TEXT,
                finished_at TEXT,
                result_message_id TEXT,
                result_json TEXT,
                PRIMARY KEY (run_id, tool_call_id),
                UNIQUE (run_id, assistant_message_id, call_index),
                FOREIGN KEY (run_id)
                    REFERENCES runtime_runs (run_id)
                    ON DELETE RESTRICT,
                FOREIGN KEY (assistant_message_id)
                    REFERENCES session_messages (message_id)
                    ON DELETE RESTRICT,
                FOREIGN KEY (result_message_id)
                    REFERENCES session_messages (message_id)
                    ON DELETE RESTRICT,
                CHECK (
                    (status = 'prepared' AND started_at IS NULL
                     AND finished_at IS NULL AND result_message_id IS NULL
                     AND result_json IS NULL)
                    OR
                    (status = 'executing' AND started_at IS NOT NULL
                     AND finished_at IS NULL AND result_message_id IS NULL
                     AND result_json IS NULL)
                    OR
                    (status = 'succeeded' AND started_at IS NOT NULL
                     AND finished_at IS NOT NULL AND result_message_id IS NOT NULL
                     AND result_json IS NOT NULL)
                    OR
                    (status = 'failed' AND finished_at IS NOT NULL
                     AND result_message_id IS NOT NULL AND result_json IS NOT NULL)
                )
            )
            """
        )
        connection.execute(
            """
            INSERT INTO tool_invocations (
                run_id, tool_call_id, assistant_message_id, call_index, name,
                arguments_sha256, replay_safe, status, created_at, started_at,
                finished_at, result_message_id, result_json
            )
            SELECT
                run_id, tool_call_id, assistant_message_id, call_index, name,
                arguments_sha256, replay_safe, status, created_at, started_at,
                finished_at, result_message_id, result_json
            FROM tool_invocations_v4
            """
        )
        connection.execute("DROP TABLE tool_invocations_v4")
        connection.execute(
            """
            CREATE INDEX idx_tool_invocations_run_status
            ON tool_invocations (run_id, status, created_at)
            """
        )
        connection.execute(
            "DELETE FROM runtime_store_schema_migrations WHERE version >= 4"
        )

    reopened_event_store = SQLiteEventStore(database)
    reopened_runtime_store = SQLiteRuntimeStore(reopened_event_store)
    migrated = reopened_runtime_store.get_tool_invocation(state.run_id, call.id)
    assert migrated == original
    with reopened_event_store.transaction() as connection:
        row = connection.execute(
            "SELECT MAX(version) AS version FROM runtime_store_schema_migrations"
        ).fetchone()
    assert row["version"] == 5
    reopened_event_store.close()

