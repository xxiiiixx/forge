"""SQLite 持久化事件仓储与事务性 Outbox。"""

from __future__ import annotations

import math
import re
import sqlite3
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import RLock
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from forge.events import RuntimeEvent, RuntimeEventData, RuntimeEventType


_SCHEMA_VERSION = 1
_MAX_PAGE_SIZE = 1000
_MAX_WORKER_ID_LENGTH = 128


class EventStoreError(RuntimeError):
    """EventStore 操作失败。"""


class EventConflictError(EventStoreError):
    """同一事件标识对应不同事件内容，或运行关联信息发生冲突。"""


class OutboxRecordNotFoundError(EventStoreError):
    """Outbox 记录不存在。"""


class OutboxLeaseLostError(EventStoreError):
    """当前 worker 已不再持有该 Outbox 记录的租约。"""


class UnsupportedSchemaVersionError(EventStoreError):
    """数据库 schema 版本高于当前代码支持的版本。"""


def _utc_datetime(value: datetime | None, field_name: str) -> datetime:
    """验证时区并将时间统一为 UTC。"""
    timestamp = value or datetime.now(UTC)
    if timestamp.tzinfo is None or timestamp.utcoffset() is None:
        raise ValueError(f"{field_name} 必须包含时区信息")
    return timestamp.astimezone(UTC)


def _encode_datetime(value: datetime) -> str:
    return _utc_datetime(value, "timestamp").isoformat(timespec="microseconds")


def _decode_datetime(value: str | None) -> datetime | None:
    if value is None:
        return None
    return datetime.fromisoformat(value).astimezone(UTC)


def _validate_worker_id(value: str) -> str:
    if not value or not value.strip() or value != value.strip():
        raise ValueError("worker_id 不能为空或包含首尾空白")
    if len(value) > _MAX_WORKER_ID_LENGTH:
        raise ValueError(f"worker_id 长度不能超过 {_MAX_WORKER_ID_LENGTH}")
    return value


class RuntimeEventDraft(BaseModel):
    """尚未分配 sequence 的新事件；sequence 只能由 EventStore 分配。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: int = Field(default=1, ge=1, strict=True)
    event_id: UUID = Field(default_factory=uuid4)
    run_id: UUID
    session_id: UUID
    type: RuntimeEventType
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    state_revision: int | None = Field(default=None, ge=0, strict=True)
    data: RuntimeEventData

    @field_validator("schema_version")
    @classmethod
    def validate_schema_version(cls, value: int) -> int:
        if value != _SCHEMA_VERSION:
            raise ValueError(f"当前仅支持事件 schema_version={_SCHEMA_VERSION}")
        return value

    @field_validator("created_at")
    @classmethod
    def normalize_created_at(cls, value: datetime) -> datetime:
        return _utc_datetime(value, "created_at")

    @model_validator(mode="after")
    def validate_event_contract(self) -> "RuntimeEventDraft":
        # 复用正式信封的类型、payload 和 state_revision 校验。
        self.to_event(sequence=1)
        return self

    def to_event(self, *, sequence: int) -> RuntimeEvent:
        """由仓储提供序号并构造完整、不可变的事件信封。"""
        return RuntimeEvent(
            schema_version=self.schema_version,
            event_id=self.event_id,
            run_id=self.run_id,
            session_id=self.session_id,
            sequence=sequence,
            type=self.type,
            created_at=self.created_at,
            state_revision=self.state_revision,
            data=self.data,
        )


@dataclass(frozen=True, slots=True)
class ClaimedOutboxEvent:
    """已被 worker 租用、等待投递的事件。"""

    event: RuntimeEvent
    attempts: int
    worker_id: str
    lease_token: UUID
    lease_expires_at: datetime


@dataclass(frozen=True, slots=True)
class OutboxStatus:
    """Outbox 记录的持久化投递状态。"""

    event_id: UUID
    attempts: int
    available_at: datetime
    published_at: datetime | None
    locked_by: str | None
    locked_until: datetime | None
    last_error_code: str | None


@dataclass(frozen=True, slots=True)
class PublishBatchResult:
    """一次 Outbox 发布轮次的统计。"""

    claimed: int
    published: int
    retried: int


class SQLiteEventStore:
    """使用 SQLite WAL、事务和租约实现的持久化事件仓储。

    每个文件数据库操作使用独立连接。内存数据库使用单连接和锁，
    适合单进程测试，不提供跨进程共享语义。
    """

    def __init__(
        self,
        database: str | Path,
        *,
        timeout_seconds: float = 10.0,
    ) -> None:
        if (
            isinstance(timeout_seconds, bool)
            or not math.isfinite(timeout_seconds)
            or timeout_seconds <= 0
        ):
            raise ValueError("timeout_seconds 必须是有限的正数")

        self._database = str(database)
        self._timeout_seconds = timeout_seconds
        self._memory = self._database == ":memory:"
        self._lock = RLock()
        self._closed = False
        self._keeper: sqlite3.Connection | None = None

        if self._memory:
            self._keeper = sqlite3.connect(
                ":memory:",
                timeout=timeout_seconds,
                isolation_level=None,
                check_same_thread=False,
            )
            self._configure_connection(self._keeper)
            self._migrate(self._keeper)
        else:
            with self._connection() as connection:
                connection.execute("PRAGMA journal_mode = WAL")
                self._migrate(connection)

    def _configure_connection(self, connection: sqlite3.Connection) -> None:
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute(f"PRAGMA busy_timeout = {int(self._timeout_seconds * 1000)}")
        connection.execute("PRAGMA synchronous = FULL")

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        if self._closed:
            raise EventStoreError("EventStore 已关闭")

        if self._memory:
            with self._lock:
                if self._keeper is None:
                    raise EventStoreError("内存数据库连接不可用")
                yield self._keeper
            return

        connection = sqlite3.connect(
            self._database,
            timeout=self._timeout_seconds,
            isolation_level=None,
        )
        self._configure_connection(connection)
        try:
            yield connection
        finally:
            connection.close()

    def _migrate(self, connection: sqlite3.Connection) -> None:
        connection.execute("BEGIN IMMEDIATE")
        try:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS schema_migrations (
                    version INTEGER PRIMARY KEY,
                    applied_at TEXT NOT NULL
                )
                """
            )
            row = connection.execute(
                "SELECT COALESCE(MAX(version), 0) AS version FROM schema_migrations"
            ).fetchone()
            current_version = int(row["version"])

            if current_version > _SCHEMA_VERSION:
                raise UnsupportedSchemaVersionError(
                    f"数据库 schema 版本 {current_version} 高于当前支持版本 {_SCHEMA_VERSION}"
                )

            if current_version < 1:
                connection.execute(
                    """
                    CREATE TABLE runtime_events (
                        event_id TEXT PRIMARY KEY,
                        run_id TEXT NOT NULL,
                        session_id TEXT NOT NULL,
                        sequence INTEGER NOT NULL CHECK (sequence > 0),
                        schema_version INTEGER NOT NULL CHECK (schema_version = 1),
                        type TEXT NOT NULL,
                        created_at TEXT NOT NULL,
                        state_revision INTEGER
                            CHECK (state_revision IS NULL OR state_revision > 0),
                        payload_json TEXT NOT NULL,
                        UNIQUE (run_id, sequence)
                    )
                    """
                )
                connection.execute(
                    """
                    CREATE INDEX idx_runtime_events_run_created
                    ON runtime_events (run_id, created_at)
                    """
                )
                connection.execute(
                    """
                    CREATE TABLE outbox (
                        event_id TEXT PRIMARY KEY,
                        available_at TEXT NOT NULL,
                        attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
                        locked_by TEXT,
                        lease_token TEXT,
                        locked_until TEXT,
                        published_at TEXT,
                        last_error_code TEXT,
                        CHECK (
                            (locked_by IS NULL AND lease_token IS NULL AND locked_until IS NULL)
                            OR
                            (locked_by IS NOT NULL AND lease_token IS NOT NULL
                             AND locked_until IS NOT NULL)
                        ),
                        FOREIGN KEY (event_id)
                            REFERENCES runtime_events (event_id)
                            ON DELETE RESTRICT
                    )
                    """
                )
                connection.execute(
                    """
                    CREATE INDEX idx_outbox_pending
                    ON outbox (published_at, available_at, locked_until)
                    """
                )
                connection.execute(
                    "INSERT INTO schema_migrations (version, applied_at) VALUES (?, ?)",
                    (_SCHEMA_VERSION, _encode_datetime(datetime.now(UTC))),
                )

            connection.commit()
        except Exception:
            connection.rollback()
            raise

    def append(self, draft: RuntimeEventDraft) -> RuntimeEvent:
        """原子追加一个事件及其 Outbox 记录。"""
        return self.append_many((draft,))[0]

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """提供共享写事务，供 RunStateStore / MessageStore 与事件一起提交。"""
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                yield connection
                connection.commit()
            except Exception:
                connection.rollback()
                raise

    def append_many(self, drafts: Iterable[RuntimeEventDraft]) -> tuple[RuntimeEvent, ...]:
        """在同一事务中追加多个事件；任意失败都会回滚整批写入。"""
        with self.transaction() as connection:
            return self.append_many_in_transaction(connection, drafts)

    def append_many_in_transaction(
        self,
        connection: sqlite3.Connection,
        drafts: Iterable[RuntimeEventDraft],
    ) -> tuple[RuntimeEvent, ...]:
        """将事件和 Outbox 写入调用方持有的事务，不自行提交或回滚。"""
        if not connection.in_transaction:
            raise EventStoreError("append_many_in_transaction 需要活动中的 SQLite 事务")

        items = tuple(drafts)
        if not items:
            return ()

        next_sequences: dict[UUID, int] = {}
        session_ids: dict[UUID, UUID] = {}
        appended: list[RuntimeEvent] = []

        for draft in items:
            existing = connection.execute(
                "SELECT payload_json FROM runtime_events WHERE event_id = ?",
                (str(draft.event_id),),
            ).fetchone()
            if existing is not None:
                stored = RuntimeEvent.model_validate_json(existing["payload_json"])
                candidate = draft.to_event(sequence=stored.sequence)
                if stored != candidate:
                    raise EventConflictError(
                        f"event_id={draft.event_id} 已存在，但事件内容不一致"
                    )
                appended.append(stored)
                continue

            if draft.run_id not in next_sequences:
                row = connection.execute(
                    """
                    SELECT COALESCE(MAX(sequence), 0) AS sequence
                    FROM runtime_events
                    WHERE run_id = ?
                    """,
                    (str(draft.run_id),),
                ).fetchone()
                next_sequences[draft.run_id] = int(row["sequence"]) + 1

                session_row = connection.execute(
                    """
                    SELECT session_id
                    FROM runtime_events
                    WHERE run_id = ?
                    ORDER BY sequence DESC
                    LIMIT 1
                    """,
                    (str(draft.run_id),),
                ).fetchone()
                if session_row is not None:
                    session_ids[draft.run_id] = UUID(session_row["session_id"])

            known_session = session_ids.get(draft.run_id)
            if known_session is not None and known_session != draft.session_id:
                raise EventConflictError(
                    f"run_id={draft.run_id} 不能关联多个 session_id"
                )

            sequence = next_sequences[draft.run_id]
            event = draft.to_event(sequence=sequence)
            payload_json = event.model_dump_json()
            connection.execute(
                """
                INSERT INTO runtime_events (
                    event_id, run_id, session_id, sequence, schema_version,
                    type, created_at, state_revision, payload_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(event.event_id),
                    str(event.run_id),
                    str(event.session_id),
                    event.sequence,
                    event.schema_version,
                    event.type.value,
                    _encode_datetime(event.created_at),
                    event.state_revision,
                    payload_json,
                ),
            )
            connection.execute(
                """
                INSERT INTO outbox (event_id, available_at)
                VALUES (?, ?)
                """,
                (str(event.event_id), _encode_datetime(datetime.now(UTC))),
            )

            next_sequences[draft.run_id] = sequence + 1
            session_ids[draft.run_id] = draft.session_id
            appended.append(event)

        return tuple(appended)

    def get_event(self, event_id: UUID) -> RuntimeEvent | None:
        with self._connection() as connection:
            row = connection.execute(
                "SELECT payload_json FROM runtime_events WHERE event_id = ?",
                (str(event_id),),
            ).fetchone()
        if row is None:
            return None
        return RuntimeEvent.model_validate_json(row["payload_json"])

    def list_events(
        self,
        run_id: UUID,
        *,
        after_sequence: int = 0,
        limit: int = 100,
    ) -> tuple[RuntimeEvent, ...]:
        """按 run-scoped sequence 升序读取事件，适用于 SSE 重放。"""
        if isinstance(after_sequence, bool) or not isinstance(after_sequence, int):
            raise ValueError("after_sequence 必须是非负整数")
        if after_sequence < 0:
            raise ValueError("after_sequence 必须是非负整数")
        if (
            isinstance(limit, bool)
            or not isinstance(limit, int)
            or not 1 <= limit <= _MAX_PAGE_SIZE
        ):
            raise ValueError(f"limit 必须在 1 到 {_MAX_PAGE_SIZE} 之间")

        with self._connection() as connection:
            rows = connection.execute(
                """
                SELECT payload_json
                FROM runtime_events
                WHERE run_id = ? AND sequence > ?
                ORDER BY sequence ASC
                LIMIT ?
                """,
                (str(run_id), after_sequence, limit),
            ).fetchall()
        return tuple(RuntimeEvent.model_validate_json(row["payload_json"]) for row in rows)

    def latest_sequence(self, run_id: UUID) -> int:
        with self._connection() as connection:
            row = connection.execute(
                """
                SELECT COALESCE(MAX(sequence), 0) AS sequence
                FROM runtime_events
                WHERE run_id = ?
                """,
                (str(run_id),),
            ).fetchone()
        return int(row["sequence"])

    def claim_outbox(
        self,
        worker_id: str,
        *,
        limit: int = 100,
        lease_seconds: float = 30.0,
        now: datetime | None = None,
    ) -> tuple[ClaimedOutboxEvent, ...]:
        """原子领取待发布记录；过期租约可被其他 worker 接管。"""
        worker_id = _validate_worker_id(worker_id)
        if (
            isinstance(limit, bool)
            or not isinstance(limit, int)
            or not 1 <= limit <= _MAX_PAGE_SIZE
        ):
            raise ValueError(f"limit 必须在 1 到 {_MAX_PAGE_SIZE} 之间")
        if (
            isinstance(lease_seconds, bool)
            or not math.isfinite(lease_seconds)
            or lease_seconds <= 0
        ):
            raise ValueError("lease_seconds 必须是有限的正数")

        timestamp = _utc_datetime(now, "now")
        expires_at = timestamp + timedelta(seconds=lease_seconds)
        timestamp_text = _encode_datetime(timestamp)
        expires_text = _encode_datetime(expires_at)

        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                rows = connection.execute(
                    """
                    SELECT o.event_id, o.attempts, e.payload_json
                    FROM outbox AS o
                    JOIN runtime_events AS e ON e.event_id = o.event_id
                    WHERE o.published_at IS NULL
                      AND o.available_at <= ?
                      AND (o.locked_until IS NULL OR o.locked_until <= ?)
                    ORDER BY o.available_at ASC, e.run_id ASC, e.sequence ASC
                    LIMIT ?
                    """,
                    (timestamp_text, timestamp_text, limit),
                ).fetchall()

                claimed: list[ClaimedOutboxEvent] = []
                for row in rows:
                    lease_token = uuid4()
                    attempts = int(row["attempts"]) + 1
                    connection.execute(
                        """
                        UPDATE outbox
                        SET attempts = ?, locked_by = ?, lease_token = ?, locked_until = ?
                        WHERE event_id = ? AND published_at IS NULL
                        """,
                        (
                            attempts,
                            worker_id,
                            str(lease_token),
                            expires_text,
                            row["event_id"],
                        ),
                    )
                    claimed.append(
                        ClaimedOutboxEvent(
                            event=RuntimeEvent.model_validate_json(row["payload_json"]),
                            attempts=attempts,
                            worker_id=worker_id,
                            lease_token=lease_token,
                            lease_expires_at=expires_at,
                        )
                    )

                connection.commit()
                return tuple(claimed)
            except Exception:
                connection.rollback()
                raise

    def mark_published(
        self,
        event_id: UUID,
        lease_token: UUID,
        *,
        now: datetime | None = None,
    ) -> bool:
        """确认投递成功；过期 worker 不能覆盖新租约的结果。"""
        published_at = _encode_datetime(_utc_datetime(now, "now"))
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                row = connection.execute(
                    "SELECT published_at, lease_token FROM outbox WHERE event_id = ?",
                    (str(event_id),),
                ).fetchone()
                if row is None:
                    raise OutboxRecordNotFoundError(f"event_id={event_id} 不存在于 Outbox")
                if row["published_at"] is not None:
                    connection.commit()
                    return False
                if row["lease_token"] != str(lease_token):
                    raise OutboxLeaseLostError(f"event_id={event_id} 的租约已失效")

                connection.execute(
                    """
                    UPDATE outbox
                    SET published_at = ?, locked_by = NULL, lease_token = NULL,
                        locked_until = NULL, last_error_code = NULL
                    WHERE event_id = ? AND lease_token = ? AND published_at IS NULL
                    """,
                    (published_at, str(event_id), str(lease_token)),
                )
                connection.commit()
                return True
            except Exception:
                connection.rollback()
                raise

    def retry_outbox(
        self,
        event_id: UUID,
        lease_token: UUID,
        *,
        available_at: datetime,
        error_code: str = "publish_failed",
    ) -> bool:
        """释放租约并安排重试；只保存稳定错误代码，不保存异常原文。"""
        if not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", error_code):
            raise ValueError("error_code 必须是小写字母开头的机器可读代码")

        available_text = _encode_datetime(_utc_datetime(available_at, "available_at"))
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                row = connection.execute(
                    "SELECT published_at, lease_token FROM outbox WHERE event_id = ?",
                    (str(event_id),),
                ).fetchone()
                if row is None:
                    raise OutboxRecordNotFoundError(f"event_id={event_id} 不存在于 Outbox")
                if row["published_at"] is not None:
                    connection.commit()
                    return False
                if row["lease_token"] != str(lease_token):
                    raise OutboxLeaseLostError(f"event_id={event_id} 的租约已失效")

                connection.execute(
                    """
                    UPDATE outbox
                    SET available_at = ?, locked_by = NULL, lease_token = NULL,
                        locked_until = NULL, last_error_code = ?
                    WHERE event_id = ? AND lease_token = ? AND published_at IS NULL
                    """,
                    (available_text, error_code, str(event_id), str(lease_token)),
                )
                connection.commit()
                return True
            except Exception:
                connection.rollback()
                raise

    def get_outbox_status(self, event_id: UUID) -> OutboxStatus | None:
        with self._connection() as connection:
            row = connection.execute(
                """
                SELECT attempts, available_at, published_at, locked_by,
                       locked_until, last_error_code
                FROM outbox
                WHERE event_id = ?
                """,
                (str(event_id),),
            ).fetchone()
        if row is None:
            return None
        available_at = _decode_datetime(row["available_at"])
        if available_at is None:
            raise EventStoreError("Outbox available_at 不应为空")
        return OutboxStatus(
            event_id=event_id,
            attempts=int(row["attempts"]),
            available_at=available_at,
            published_at=_decode_datetime(row["published_at"]),
            locked_by=row["locked_by"],
            locked_until=_decode_datetime(row["locked_until"]),
            last_error_code=row["last_error_code"],
        )

    def pending_outbox_count(self) -> int:
        with self._connection() as connection:
            row = connection.execute(
                "SELECT COUNT(*) AS count FROM outbox WHERE published_at IS NULL"
            ).fetchone()
        return int(row["count"])

    def close(self) -> None:
        """关闭仓储；文件数据库没有常驻连接。"""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            if self._keeper is not None:
                self._keeper.close()
                self._keeper = None

    def __enter__(self) -> "SQLiteEventStore":
        if self._closed:
            raise EventStoreError("EventStore 已关闭")
        return self

    def __exit__(self, *_: object) -> None:
        self.close()


class OutboxPublisher:
    """将 Outbox 记录交给同步发布回调，并在失败时安排指数退避重试。

    发布回调应以 event_id 作为消费者幂等键。若发布成功后进程在确认前崩溃，
    事件会在租约过期后再次投递，这是有意提供的 at-least-once 语义。
    """

    def __init__(
        self,
        store: SQLiteEventStore,
        publish: Callable[[RuntimeEvent], None],
        *,
        worker_id: str | None = None,
        batch_size: int = 100,
        lease_seconds: float = 30.0,
        base_retry_delay_seconds: float = 1.0,
        max_retry_delay_seconds: float = 60.0,
    ) -> None:
        if (
            isinstance(batch_size, bool)
            or not isinstance(batch_size, int)
            or not 1 <= batch_size <= _MAX_PAGE_SIZE
        ):
            raise ValueError(f"batch_size 必须在 1 到 {_MAX_PAGE_SIZE} 之间")
        if (
            isinstance(lease_seconds, bool)
            or not math.isfinite(lease_seconds)
            or lease_seconds <= 0
        ):
            raise ValueError("lease_seconds 必须是有限的正数")
        if (
            isinstance(base_retry_delay_seconds, bool)
            or not math.isfinite(base_retry_delay_seconds)
            or base_retry_delay_seconds <= 0
        ):
            raise ValueError("base_retry_delay_seconds 必须是有限的正数")
        if (
            isinstance(max_retry_delay_seconds, bool)
            or not math.isfinite(max_retry_delay_seconds)
            or max_retry_delay_seconds < base_retry_delay_seconds
        ):
            raise ValueError("max_retry_delay_seconds 必须大于或等于基础重试间隔")

        self._store = store
        self._publish = publish
        self._worker_id = _validate_worker_id(worker_id or f"publisher-{uuid4()}")
        self._batch_size = batch_size
        self._lease_seconds = lease_seconds
        self._base_retry_delay_seconds = base_retry_delay_seconds
        self._max_retry_delay_seconds = max_retry_delay_seconds

    def publish_once(self, *, now: datetime | None = None) -> PublishBatchResult:
        """领取并处理一批事件；单条失败不会阻止同批其他事件继续发布。"""
        timestamp = _utc_datetime(now, "now")
        claimed = self._store.claim_outbox(
            self._worker_id,
            limit=self._batch_size,
            lease_seconds=self._lease_seconds,
            now=timestamp,
        )

        published = 0
        retried = 0
        for item in claimed:
            try:
                self._publish(item.event)
            except Exception:
                exponent = min(item.attempts - 1, 30)
                delay = min(
                    self._base_retry_delay_seconds * (2**exponent),
                    self._max_retry_delay_seconds,
                )
                retry_base = max(timestamp, datetime.now(UTC))
                self._store.retry_outbox(
                    item.event.event_id,
                    item.lease_token,
                    available_at=retry_base + timedelta(seconds=delay),
                )
                retried += 1
            else:
                self._store.mark_published(item.event.event_id, item.lease_token)
                published += 1

        return PublishBatchResult(
            claimed=len(claimed),
            published=published,
            retried=retried,
        )
