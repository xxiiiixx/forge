"""共享 SQLite 数据库中的运行状态、会话消息与事件事务。"""

import sqlite3
from collections.abc import Iterable
from datetime import UTC, datetime
from uuid import UUID

from pydantic import Field

from forge.base import ImmutableModel
from forge.events import RuntimeEvent
from forge.models import Message, RunState, RunStatus, ToolCall, ToolResult
from forge.persistence.event_store import RuntimeEventDraft, SQLiteEventStore
from forge.persistence.tool_execution import (
    StoredToolExecution,
    ToolExecutionStatus,
)


class RuntimeStoreError(RuntimeError):
    """运行状态或会话消息仓储操作失败。"""


class RunNotFoundError(RuntimeStoreError, LookupError):
    """指定运行任务不存在。"""


class RunConflictError(RuntimeStoreError):
    """运行任务 revision 或所属会话发生冲突。"""


class MessageConflictError(RuntimeStoreError):
    """同一消息 ID 对应不同内容或不同运行归属。"""


class ToolExecutionConflictError(RuntimeStoreError):
    """工具执行记录发生状态或内容冲突。"""


class MessageSequenceConflictError(RuntimeStoreError):
    """会话消息游标已变化，拒绝基于过期游标追加消息。"""


class StoredMessage(ImmutableModel):
    """带有会话内顺序及运行归属的持久化消息记录。"""

    session_id: UUID = Field(description="所属会话标识")
    run_id: UUID = Field(description="生成该消息的运行任务标识")
    sequence: int = Field(gt=0, strict=True, description="会话内单调递增的消息序号")
    message: Message = Field(description="标准化且不可变的消息内容")


class SQLiteRuntimeStore:
    """将 RunState、会话消息和 RuntimeEvent 写入同一个 SQLite 事务。

    本仓储复用 SQLiteEventStore 的连接和写事务，因此 commit_run_update 可以
    原子提交运行状态、消息、RuntimeEvent 与 Outbox。仓储不拥有 EventStore，
    调用方负责在所有仓储使用完毕后关闭 EventStore。
    """

    # 独立于 EventStore 的迁移版本，运行仓储结构变化时递增。
    _SCHEMA_VERSION = 2
    # 消息分页上限，避免一次查询加载过多会话历史。
    _MAX_MESSAGE_PAGE_SIZE = 1000

    def __init__(self, event_store: SQLiteEventStore) -> None:
        if not isinstance(event_store, SQLiteEventStore):
            raise TypeError("event_store 必须是 SQLiteEventStore 实例")
        self._event_store = event_store
        self._migrate()

    def _migrate(self) -> None:
        """创建运行状态和会话消息表；迁移版本独立于事件表。"""
        with self._event_store.transaction() as connection:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS runtime_store_schema_migrations (
                    version INTEGER PRIMARY KEY,
                    applied_at TEXT NOT NULL
                )
                """
            )
            row = connection.execute(
                """
                SELECT COALESCE(MAX(version), 0) AS version
                FROM runtime_store_schema_migrations
                """
            ).fetchone()
            current_version = int(row["version"])

            if current_version > self._SCHEMA_VERSION:
                raise RuntimeStoreError(
                    "运行仓储数据库版本高于当前代码支持的版本"
                )

            if current_version < self._SCHEMA_VERSION:
                connection.execute(
                    """
                    CREATE TABLE runtime_runs (
                        run_id TEXT PRIMARY KEY,
                        session_id TEXT NOT NULL,
                        revision INTEGER NOT NULL CHECK (revision >= 0),
                        status TEXT NOT NULL,
                        payload_json TEXT NOT NULL
                    )
                    """
                )
                connection.execute(
                    """
                    CREATE INDEX idx_runtime_runs_session
                    ON runtime_runs (session_id, status)
                    """
                )
                connection.execute(
                    """
                    CREATE TABLE session_messages (
                        session_id TEXT NOT NULL,
                        sequence INTEGER NOT NULL CHECK (sequence > 0),
                        message_id TEXT NOT NULL UNIQUE,
                        run_id TEXT NOT NULL,
                        created_at TEXT NOT NULL,
                        payload_json TEXT NOT NULL,
                        PRIMARY KEY (session_id, sequence),
                        FOREIGN KEY (run_id)
                            REFERENCES runtime_runs (run_id)
                            ON DELETE RESTRICT
                    )
                    """
                )
                connection.execute(
                    """
                    CREATE INDEX idx_session_messages_run
                    ON session_messages (run_id, sequence)
                    """
                )
                connection.execute(
                    """
                    INSERT INTO runtime_store_schema_migrations (version, applied_at)
                    VALUES (?, ?)
                    """,
                    (1, datetime.now(UTC).isoformat()),
                )

            if current_version < 2:
                connection.execute(
                    """
                    CREATE TABLE tool_executions (
                        run_id TEXT NOT NULL,
                        tool_call_id TEXT NOT NULL,
                        status TEXT NOT NULL,
                        payload_json TEXT NOT NULL,
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL,
                        PRIMARY KEY (run_id, tool_call_id),
                        FOREIGN KEY (run_id)
                            REFERENCES runtime_runs (run_id)
                            ON DELETE RESTRICT
                    )
                    """
                )
                connection.execute(
                    """
                    CREATE INDEX idx_tool_executions_status
                    ON tool_executions (run_id, status)
                    """
                )
                connection.execute(
                    """
                    INSERT INTO runtime_store_schema_migrations (version, applied_at)
                    VALUES (?, ?)
                    """,
                    (2, datetime.now(UTC).isoformat()),
                )

    def create_run(self, state: RunState) -> RunState:
        """创建 revision=0 的排队任务；相同初始快照的重试具有幂等性。"""
        if not isinstance(state, RunState):
            raise TypeError("state 必须是 RunState 实例")
        if state.status != RunStatus.QUEUED or state.revision != 0:
            raise ValueError("新运行必须处于 queued 状态且 revision 为 0")
        if state.message_cursor != 0:
            raise ValueError("新运行的 message_cursor 必须为 0")

        with self._event_store.transaction() as connection:
            row = connection.execute(
                "SELECT payload_json FROM runtime_runs WHERE run_id = ?",
                (str(state.run_id),),
            ).fetchone()
            if row is not None:
                stored = RunState.model_validate_json(row["payload_json"])
                if stored == state:
                    return stored
                raise RunConflictError(f"run_id={state.run_id} 已存在且内容不同")

            self._insert_run(connection, state)
            return state

    def get_run(self, run_id: UUID) -> RunState | None:
        """按运行 ID 读取不可变状态快照；不存在时返回 None。"""
        if not isinstance(run_id, UUID):
            raise TypeError("run_id 必须是 UUID")
        with self._event_store.transaction() as connection:
            row = connection.execute(
                "SELECT payload_json FROM runtime_runs WHERE run_id = ?",
                (str(run_id),),
            ).fetchone()
        if row is None:
            return None
        return RunState.model_validate_json(row["payload_json"])

    def save_run(self, state: RunState, *, expected_revision: int) -> RunState:
        """使用 revision compare-and-swap 保存状态，拒绝覆盖其他 worker 的更新。"""
        self._validate_next_revision(state, expected_revision)
        with self._event_store.transaction() as connection:
            row = self._get_run_row(connection, state.run_id)
            if row is None:
                raise RunNotFoundError(f"run_id={state.run_id} 不存在")
            self._check_run_revision(row, state, expected_revision)
            self._check_message_cursor(connection, state)

            connection.execute(
                """
                UPDATE runtime_runs
                SET revision = ?, status = ?, payload_json = ?
                WHERE run_id = ? AND revision = ?
                """,
                (
                    state.revision,
                    state.status.value,
                    state.model_dump_json(),
                    str(state.run_id),
                    expected_revision,
                ),
            )
        return state

    def append_message(
        self,
        session_id: UUID,
        run_id: UUID,
        message: Message,
        *,
        expected_session_sequence: int | None = None,
    ) -> StoredMessage:
        """追加一条消息并分配会话内序号；相同消息 ID 的相同重试不会重复插入。"""
        stored = self.append_messages(
            session_id,
            run_id,
            (message,),
            expected_session_sequence=expected_session_sequence,
        )
        return stored[0]

    def append_messages(
        self,
        session_id: UUID,
        run_id: UUID,
        messages: Iterable[Message],
        *,
        expected_session_sequence: int | None = None,
    ) -> tuple[StoredMessage, ...]:
        """在一个事务中追加消息批次，并按输入顺序分配连续会话序号。"""
        if not isinstance(session_id, UUID) or not isinstance(run_id, UUID):
            raise TypeError("session_id 和 run_id 必须是 UUID")
        items = tuple(messages)
        if any(not isinstance(message, Message) for message in items):
            raise TypeError("messages 中的每一项都必须是 Message")
        self._validate_unique_message_ids(items)
        self._validate_optional_sequence(expected_session_sequence)

        if not items:
            return ()

        with self._event_store.transaction() as connection:
            return self._append_messages_in_transaction(
                connection,
                session_id,
                run_id,
                items,
                expected_session_sequence=expected_session_sequence,
            )

    def get_message(self, message_id: UUID) -> StoredMessage | None:
        """按全局唯一消息 ID 读取消息及其会话序号。"""
        if not isinstance(message_id, UUID):
            raise TypeError("message_id 必须是 UUID")
        with self._event_store.transaction() as connection:
            row = connection.execute(
                """
                SELECT session_id, run_id, sequence, payload_json
                FROM session_messages
                WHERE message_id = ?
                """,
                (str(message_id),),
            ).fetchone()
        return self._stored_message(row) if row is not None else None

    def list_messages(
        self,
        session_id: UUID,
        *,
        after_sequence: int = 0,
        limit: int = 100,
        run_id: UUID | None = None,
    ) -> tuple[StoredMessage, ...]:
        """按会话序号读取消息；可选按 run_id 过滤。"""
        if not isinstance(session_id, UUID):
            raise TypeError("session_id 必须是 UUID")
        self._validate_non_negative_integer(after_sequence, "after_sequence")
        self._validate_page_size(limit)
        if run_id is not None and not isinstance(run_id, UUID):
            raise TypeError("run_id 必须是 UUID 或 None")

        query = (
            "SELECT session_id, run_id, sequence, payload_json "
            "FROM session_messages WHERE session_id = ? AND sequence > ?"
        )
        parameters: list[object] = [str(session_id), after_sequence]
        if run_id is not None:
            query += " AND run_id = ?"
            parameters.append(str(run_id))
        query += " ORDER BY sequence ASC LIMIT ?"
        parameters.append(limit)

        with self._event_store.transaction() as connection:
            rows = connection.execute(query, tuple(parameters)).fetchall()
        return tuple(self._stored_message(row) for row in rows)

    def latest_message_sequence(self, session_id: UUID) -> int:
        """返回会话当前最大的消息序号；空会话返回 0。"""
        if not isinstance(session_id, UUID):
            raise TypeError("session_id 必须是 UUID")
        with self._event_store.transaction() as connection:
            row = connection.execute(
                """
                SELECT COALESCE(MAX(sequence), 0) AS sequence
                FROM session_messages
                WHERE session_id = ?
                """,
                (str(session_id),),
            ).fetchone()
        return int(row["sequence"])

    def commit_run_update(
        self,
        state: RunState,
        *,
        expected_revision: int,
        messages: Iterable[Message] = (),
        events: Iterable[RuntimeEventDraft] = (),
        expected_session_sequence: int | None = None,
    ) -> tuple[RunState, tuple[StoredMessage, ...], tuple[RuntimeEvent, ...]]:
        """原子提交新状态、消息、事件和 Outbox，适用于运行时检查点。

        state.revision 必须等于 expected_revision + 1。仓储会将本次运行最新
        的会话消息序号写入 message_cursor，并在同一事务中追加事件和 Outbox。
        """
        self._validate_next_revision(state, expected_revision)
        message_items = tuple(messages)
        event_items = tuple(events)
        if any(not isinstance(message, Message) for message in message_items):
            raise TypeError("messages 中的每一项都必须是 Message")
        self._validate_unique_message_ids(message_items)
        self._validate_optional_sequence(expected_session_sequence)

        if any(not isinstance(event, RuntimeEventDraft) for event in event_items):
            raise TypeError("events 中的每一项都必须是 RuntimeEventDraft")
        for event in event_items:
            if event.run_id != state.run_id or event.session_id != state.session_id:
                raise ValueError("事件必须属于正在提交的 run_id 和 session_id")
            if event.state_revision is not None and event.state_revision != state.revision:
                raise ValueError("事件 state_revision 必须与本次提交的 RunState revision 一致")

        with self._event_store.transaction() as connection:
            row = self._get_run_row(connection, state.run_id)
            if row is None:
                raise RunNotFoundError(f"run_id={state.run_id} 不存在")
            self._check_run_revision(row, state, expected_revision)

            stored_messages = self._append_messages_in_transaction(
                connection,
                state.session_id,
                state.run_id,
                message_items,
                expected_session_sequence=expected_session_sequence,
            )

            run_cursor_row = connection.execute(
                """
                SELECT COALESCE(MAX(sequence), 0) AS sequence
                FROM session_messages
                WHERE run_id = ?
                """,
                (str(state.run_id),),
            ).fetchone()
            latest_run_sequence = int(run_cursor_row["sequence"])
            if state.message_cursor > latest_run_sequence:
                raise RuntimeStoreError("RunState.message_cursor 指向不存在的消息")

            state_data = state.model_dump(mode="python")
            state_data["message_cursor"] = latest_run_sequence
            committed_state = RunState.model_validate(state_data)

            connection.execute(
                """
                UPDATE runtime_runs
                SET revision = ?, status = ?, payload_json = ?
                WHERE run_id = ? AND revision = ?
                """,
                (
                    committed_state.revision,
                    committed_state.status.value,
                    committed_state.model_dump_json(),
                    str(committed_state.run_id),
                    expected_revision,
                ),
            )
            stored_events = self._event_store.append_many_in_transaction(
                connection,
                event_items,
            )

            return committed_state, stored_messages, stored_events


    def prepare_tool_executions(
        self,
        run_id: UUID,
        tool_calls: Iterable[ToolCall],
    ) -> tuple[StoredToolExecution, ...]:
        """在任何处理函数执行前，持久化一批 prepared 工具调用。"""
        if not isinstance(run_id, UUID):
            raise TypeError("run_id 必须是 UUID")
        calls = tuple(tool_calls)
        if any(not isinstance(call, ToolCall) for call in calls):
            raise TypeError("tool_calls 中的每一项都必须是 ToolCall")
        ids = [call.id for call in calls]
        if len(ids) != len(set(ids)):
            raise ValueError("同一批工具调用不能包含重复 ID")
        if not calls:
            return ()

        now = datetime.now(UTC)
        with self._event_store.transaction() as connection:
            run = connection.execute(
                "SELECT status FROM runtime_runs WHERE run_id = ?",
                (str(run_id),),
            ).fetchone()
            if run is None:
                raise RunNotFoundError(f"run_id={run_id} 不存在")
            if run["status"] != RunStatus.RUNNING.value:
                raise RunConflictError("只有 running 状态的任务才能准备工具执行")

            records: list[StoredToolExecution] = []
            for call in calls:
                row = connection.execute(
                    """
                    SELECT payload_json FROM tool_executions
                    WHERE run_id = ? AND tool_call_id = ?
                    """,
                    (str(run_id), str(call.id)),
                ).fetchone()
                if row is not None:
                    existing = StoredToolExecution.model_validate_json(row["payload_json"])
                    if existing.tool_call != call:
                        raise ToolExecutionConflictError("相同 ToolCall ID 对应不同调用内容")
                    records.append(existing)
                    continue

                record = StoredToolExecution(
                    run_id=run_id,
                    tool_call=call,
                    status=ToolExecutionStatus.PREPARED,
                    created_at=now,
                    updated_at=now,
                )
                connection.execute(
                    """
                    INSERT INTO tool_executions (
                        run_id, tool_call_id, status, payload_json, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        str(run_id),
                        str(call.id),
                        record.status.value,
                        record.model_dump_json(),
                        record.created_at.isoformat(),
                        record.updated_at.isoformat(),
                    ),
                )
                records.append(record)
        return tuple(records)

    def mark_tool_execution_running(self, run_id: UUID, tool_call_id: UUID) -> StoredToolExecution:
        """通过条件更新领取 prepared 调用；running 不能被另一个 worker 重领。"""
        record = self._get_tool_execution(run_id, tool_call_id)
        if record is None:
            raise ToolExecutionConflictError("工具执行记录不存在")
        if record.status != ToolExecutionStatus.PREPARED:
            raise ToolExecutionConflictError(
                f"只有 prepared 调用能启动，当前状态为 {record.status.value}"
            )
        updated = record.model_copy(
            update={"status": ToolExecutionStatus.RUNNING, "updated_at": datetime.now(UTC)}
        )
        with self._event_store.transaction() as connection:
            cursor = connection.execute(
                """
                UPDATE tool_executions
                SET status = ?, payload_json = ?, updated_at = ?
                WHERE run_id = ? AND tool_call_id = ? AND status = ?
                """,
                (
                    updated.status.value,
                    updated.model_dump_json(),
                    updated.updated_at.isoformat(),
                    str(run_id),
                    str(tool_call_id),
                    ToolExecutionStatus.PREPARED.value,
                ),
            )
            if cursor.rowcount != 1:
                raise ToolExecutionConflictError("工具执行记录已被其他 worker 领取")
        return updated

    def finish_tool_execution(self, run_id: UUID, result: ToolResult) -> StoredToolExecution:
        """保存已知的工具最终结果；相同结果重试幂等，不同结果拒绝覆盖。"""
        if not isinstance(result, ToolResult):
            raise TypeError("result 必须是 ToolResult 实例")
        record = self._get_tool_execution(run_id, result.tool_call_id)
        if record is None:
            raise ToolExecutionConflictError("工具执行记录不存在")
        if result.name != record.tool_call.name:
            raise ToolExecutionConflictError("工具结果名称与原始调用不一致")
        target = (
            ToolExecutionStatus.FAILED
            if result.error is not None
            else ToolExecutionStatus.COMPLETED
        )
        if record.status in {ToolExecutionStatus.COMPLETED, ToolExecutionStatus.FAILED}:
            if record.result == result:
                return record
            raise ToolExecutionConflictError("工具执行已结束，拒绝覆盖不同结果")
        if record.status != ToolExecutionStatus.RUNNING:
            raise ToolExecutionConflictError(
                f"只有 running 调用能保存结果，当前状态为 {record.status.value}"
            )
        updated = record.model_copy(
            update={"status": target, "result": result, "updated_at": datetime.now(UTC)}
        )
        with self._event_store.transaction() as connection:
            cursor = connection.execute(
                """
                UPDATE tool_executions
                SET status = ?, payload_json = ?, updated_at = ?
                WHERE run_id = ? AND tool_call_id = ? AND status = ?
                """,
                (
                    updated.status.value,
                    updated.model_dump_json(),
                    updated.updated_at.isoformat(),
                    str(run_id),
                    str(result.tool_call_id),
                    ToolExecutionStatus.RUNNING.value,
                ),
            )
            if cursor.rowcount != 1:
                raise ToolExecutionConflictError("工具执行状态已被其他 worker 修改")
        return updated

    def mark_running_tool_executions_unknown(self, run_id: UUID) -> tuple[StoredToolExecution, ...]:
        """恢复扫描时将遗留 running 调用标为 unknown，绝不自动重放。"""
        if not isinstance(run_id, UUID):
            raise TypeError("run_id 必须是 UUID")
        with self._event_store.transaction() as connection:
            rows = connection.execute(
                """
                SELECT payload_json FROM tool_executions
                WHERE run_id = ? AND status = ?
                ORDER BY created_at, tool_call_id
                """,
                (str(run_id), ToolExecutionStatus.RUNNING.value),
            ).fetchall()
            updated_records: list[StoredToolExecution] = []
            now = datetime.now(UTC)
            for row in rows:
                record = StoredToolExecution.model_validate_json(row["payload_json"])
                updated = record.model_copy(
                    update={"status": ToolExecutionStatus.UNKNOWN, "updated_at": now}
                )
                connection.execute(
                    """
                    UPDATE tool_executions
                    SET status = ?, payload_json = ?, updated_at = ?
                    WHERE run_id = ? AND tool_call_id = ? AND status = ?
                    """,
                    (
                        updated.status.value,
                        updated.model_dump_json(),
                        now.isoformat(),
                        str(run_id),
                        str(record.tool_call.id),
                        ToolExecutionStatus.RUNNING.value,
                    ),
                )
                updated_records.append(updated)
        return tuple(updated_records)

    def list_tool_executions(self, run_id: UUID) -> tuple[StoredToolExecution, ...]:
        """按创建顺序列出运行任务的工具执行记录。"""
        if not isinstance(run_id, UUID):
            raise TypeError("run_id 必须是 UUID")
        with self._event_store.transaction() as connection:
            rows = connection.execute(
                """
                SELECT payload_json FROM tool_executions
                WHERE run_id = ?
                ORDER BY created_at, tool_call_id
                """,
                (str(run_id),),
            ).fetchall()
        return tuple(StoredToolExecution.model_validate_json(row["payload_json"]) for row in rows)

    def _get_tool_execution(
        self,
        run_id: UUID,
        tool_call_id: UUID,
    ) -> StoredToolExecution | None:
        if not isinstance(run_id, UUID) or not isinstance(tool_call_id, UUID):
            raise TypeError("run_id 和 tool_call_id 必须是 UUID")
        with self._event_store.transaction() as connection:
            row = connection.execute(
                """
                SELECT payload_json FROM tool_executions
                WHERE run_id = ? AND tool_call_id = ?
                """,
                (str(run_id), str(tool_call_id)),
            ).fetchone()
        return StoredToolExecution.model_validate_json(row["payload_json"]) if row else None

    @staticmethod
    def _insert_run(connection: sqlite3.Connection, state: RunState) -> None:
        """在调用方事务中插入初始运行状态。"""
        connection.execute(
            """
            INSERT INTO runtime_runs (run_id, session_id, revision, status, payload_json)
            VALUES (?, ?, ?, ?, ?)
            """,
            (
                str(state.run_id),
                str(state.session_id),
                state.revision,
                state.status.value,
                state.model_dump_json(),
            ),
        )

    @staticmethod
    def _get_run_row(connection: sqlite3.Connection, run_id: UUID) -> sqlite3.Row | None:
        return connection.execute(
            """
            SELECT session_id, revision, status, payload_json
            FROM runtime_runs
            WHERE run_id = ?
            """,
            (str(run_id),),
        ).fetchone()

    @staticmethod
    def _check_run_revision(
        row: sqlite3.Row,
        state: RunState,
        expected_revision: int,
    ) -> None:
        """检查运行归属和旧 revision，避免跨会话写入或丢失更新。"""
        if row["session_id"] != str(state.session_id):
            raise RunConflictError("run_id 不能更换所属 session_id")
        if int(row["revision"]) != expected_revision:
            raise RunConflictError(
                f"运行状态 revision 冲突：期望 {expected_revision}，"
                f"实际为 {row['revision']}"
            )

    @staticmethod
    def _validate_next_revision(state: RunState, expected_revision: int) -> None:
        if not isinstance(state, RunState):
            raise TypeError("state 必须是 RunState 实例")
        SQLiteRuntimeStore._validate_non_negative_integer(
            expected_revision,
            "expected_revision",
        )
        if state.revision != expected_revision + 1:
            raise ValueError("新 RunState.revision 必须等于 expected_revision + 1")

    @staticmethod
    def _check_message_cursor(connection: sqlite3.Connection, state: RunState) -> None:
        """拒绝把运行游标推进到尚未持久化的会话消息位置。"""
        row = connection.execute(
            """
            SELECT COALESCE(MAX(sequence), 0) AS sequence
            FROM session_messages
            WHERE run_id = ?
            """,
            (str(state.run_id),),
        ).fetchone()
        if state.message_cursor > int(row["sequence"]):
            raise RuntimeStoreError("RunState.message_cursor 指向不存在的消息")

    def _append_messages_in_transaction(
        self,
        connection: sqlite3.Connection,
        session_id: UUID,
        run_id: UUID,
        messages: tuple[Message, ...],
        *,
        expected_session_sequence: int | None,
    ) -> tuple[StoredMessage, ...]:
        """在现有事务中写入消息；由 BEGIN IMMEDIATE 串行分配会话序号。"""
        run_row = self._get_run_row(connection, run_id)
        if run_row is None:
            raise RunNotFoundError(f"run_id={run_id} 不存在")
        if run_row["session_id"] != str(session_id):
            raise RunConflictError("消息的 session_id 必须与运行所属会话一致")

        existing_by_id: dict[UUID, StoredMessage] = {}
        for message in messages:
            row = connection.execute(
                """
                SELECT session_id, run_id, sequence, payload_json
                FROM session_messages
                WHERE message_id = ?
                """,
                (str(message.id),),
            ).fetchone()
            if row is None:
                continue
            existing = self._stored_message(row)
            if (
                existing.session_id != session_id
                or existing.run_id != run_id
                or existing.message != message
            ):
                raise MessageConflictError(
                    f"message_id={message.id} 已存在，但内容或运行归属不一致"
                )
            existing_by_id[message.id] = existing

        sequence_row = connection.execute(
            """
            SELECT COALESCE(MAX(sequence), 0) AS sequence
            FROM session_messages
            WHERE session_id = ?
            """,
            (str(session_id),),
        ).fetchone()
        sequence = int(sequence_row["sequence"])

        # 幂等重试即使携带旧游标也可返回原记录；只要批次包含新消息，就必须 CAS。
        if (
            expected_session_sequence is not None
            and sequence != expected_session_sequence
            and len(existing_by_id) != len(messages)
        ):
            raise MessageSequenceConflictError(
                f"会话消息序号冲突：期望 {expected_session_sequence}，实际为 {sequence}"
            )

        stored: list[StoredMessage] = []
        for message in messages:
            existing = existing_by_id.get(message.id)
            if existing is not None:
                stored.append(existing)
                continue

            sequence += 1
            connection.execute(
                """
                INSERT INTO session_messages (
                    session_id, sequence, message_id, run_id, created_at, payload_json
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    str(session_id),
                    sequence,
                    str(message.id),
                    str(run_id),
                    message.created_at.isoformat(timespec="microseconds"),
                    message.model_dump_json(),
                ),
            )
            stored.append(
                StoredMessage(
                    session_id=session_id,
                    run_id=run_id,
                    sequence=sequence,
                    message=message,
                )
            )

        return tuple(stored)

    @staticmethod
    def _stored_message(row: sqlite3.Row) -> StoredMessage:
        return StoredMessage(
            session_id=UUID(row["session_id"]),
            run_id=UUID(row["run_id"]),
            sequence=int(row["sequence"]),
            message=Message.model_validate_json(row["payload_json"]),
        )

    @staticmethod
    def _validate_unique_message_ids(messages: tuple[Message, ...]) -> None:
        ids = [message.id for message in messages]
        if len(ids) != len(set(ids)):
            raise ValueError("同一批消息不能包含重复的 message ID")

    @staticmethod
    def _validate_optional_sequence(value: int | None) -> None:
        if value is not None:
            SQLiteRuntimeStore._validate_non_negative_integer(
                value,
                "expected_session_sequence",
            )

    @staticmethod
    def _validate_non_negative_integer(value: int, field_name: str) -> None:
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ValueError(f"{field_name} 必须是非负整数")

    @staticmethod
    def _validate_page_size(value: int) -> None:
        if isinstance(value, bool) or not isinstance(value, int):
            raise TypeError("limit 必须是整数")
        if not 1 <= value <= SQLiteRuntimeStore._MAX_MESSAGE_PAGE_SIZE:
            raise ValueError(f"limit 必须在 1 到 {SQLiteRuntimeStore._MAX_MESSAGE_PAGE_SIZE} 之间")
