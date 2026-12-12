"""SQLite EventStore 与 Transactional Outbox 的单元测试。"""

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
import sqlite3
from uuid import UUID, uuid4

import pytest
from pydantic import ValidationError

from forge.events import AssistantDeltaData, RuntimeEventType
from forge.persistence import (
    EventConflictError,
    OutboxLeaseLostError,
    OutboxPublisher,
    RuntimeEventDraft,
    SQLiteEventStore,
)


RUN_ID = UUID("10000000-0000-0000-0000-000000000001")
SESSION_ID = UUID("20000000-0000-0000-0000-000000000001")
RESPONSE_ID = UUID("30000000-0000-0000-0000-000000000001")
CREATED = datetime(2026, 12, 12, 8, 0, tzinfo=UTC)


def make_draft(
    *,
    run_id: UUID = RUN_ID,
    session_id: UUID = SESSION_ID,
    event_id: UUID | None = None,
    content: str = "hello",
) -> RuntimeEventDraft:
    return RuntimeEventDraft(
        event_id=event_id or uuid4(),
        run_id=run_id,
        session_id=session_id,
        type=RuntimeEventType.ASSISTANT_DELTA,
        created_at=CREATED,
        data=AssistantDeltaData(
            response_id=RESPONSE_ID,
            chunk_index=0,
            content=content,
        ),
    )


def future_now(seconds: float = 1.0) -> datetime:
    return datetime.now(UTC) + timedelta(seconds=seconds)


def test_migrations_are_idempotent(tmp_path) -> None:
    database = tmp_path / "events.sqlite3"
    first = SQLiteEventStore(database)
    first.close()

    second = SQLiteEventStore(database)
    assert second.latest_sequence(RUN_ID) == 0
    assert second.pending_outbox_count() == 0
    second.close()

    with sqlite3.connect(database) as connection:
        versions = connection.execute(
            "SELECT version FROM schema_migrations ORDER BY version"
        ).fetchall()
    assert versions == [(1,)]


def test_memory_database_is_supported_for_single_process_tests() -> None:
    store = SQLiteEventStore(":memory:")

    event = store.append(make_draft())

    assert event.sequence == 1
    assert store.get_event(event.event_id) == event
    assert store.pending_outbox_count() == 1
    store.close()


def test_append_allocates_sequence_and_creates_outbox_atomically(tmp_path) -> None:
    store = SQLiteEventStore(tmp_path / "events.sqlite3")

    first = store.append(make_draft())
    second = store.append(make_draft(content="second"))

    assert first.sequence == 1
    assert second.sequence == 2
    assert store.latest_sequence(RUN_ID) == 2
    assert store.pending_outbox_count() == 2
    assert store.get_event(first.event_id) == first
    store.close()


def test_append_is_idempotent_for_same_event_id_and_content(tmp_path) -> None:
    store = SQLiteEventStore(tmp_path / "events.sqlite3")
    draft = make_draft(event_id=uuid4())

    first = store.append(draft)
    retry = store.append(draft)

    assert retry == first
    assert retry.sequence == 1
    assert store.latest_sequence(RUN_ID) == 1
    assert store.pending_outbox_count() == 1
    store.close()


def test_append_rejects_reused_event_id_with_different_content(tmp_path) -> None:
    store = SQLiteEventStore(tmp_path / "events.sqlite3")
    event_id = uuid4()
    store.append(make_draft(event_id=event_id, content="original"))

    with pytest.raises(EventConflictError, match="内容不一致"):
        store.append(make_draft(event_id=event_id, content="changed"))

    assert store.latest_sequence(RUN_ID) == 1
    assert store.pending_outbox_count() == 1
    store.close()


def test_append_rejects_a_run_linked_to_multiple_sessions(tmp_path) -> None:
    store = SQLiteEventStore(tmp_path / "events.sqlite3")
    store.append(make_draft())

    with pytest.raises(EventConflictError, match="多个 session_id"):
        store.append(make_draft(session_id=uuid4()))

    assert store.latest_sequence(RUN_ID) == 1
    store.close()


def test_append_many_is_atomic_and_allocates_contiguous_sequences(tmp_path) -> None:
    store = SQLiteEventStore(tmp_path / "events.sqlite3")
    drafts = [make_draft(content=f"chunk-{index}") for index in range(4)]

    events = store.append_many(drafts)

    assert [event.sequence for event in events] == [1, 2, 3, 4]
    assert store.latest_sequence(RUN_ID) == 4
    assert store.pending_outbox_count() == 4
    store.close()


def test_shared_transaction_rolls_back_event_and_outbox_together(tmp_path) -> None:
    store = SQLiteEventStore(tmp_path / "events.sqlite3")
    draft = make_draft()

    with pytest.raises(RuntimeError, match="abort transaction"):
        with store.transaction() as connection:
            store.append_many_in_transaction(connection, [draft])
            connection.execute(
                "CREATE TABLE transaction_probe (value TEXT NOT NULL)"
            )
            connection.execute(
                "INSERT INTO transaction_probe (value) VALUES (?)",
                ("uncommitted",),
            )
            raise RuntimeError("abort transaction")

    assert store.latest_sequence(RUN_ID) == 0
    assert store.pending_outbox_count() == 0
    with sqlite3.connect(store._database) as connection:
        table = connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' "
            "AND name = 'transaction_probe'"
        ).fetchone()
    assert table is None
    store.close()


def test_append_many_rolls_back_all_writes_on_conflict(tmp_path) -> None:
    store = SQLiteEventStore(tmp_path / "events.sqlite3")
    duplicate_id = uuid4()
    store.append(make_draft(event_id=duplicate_id, content="original"))

    with pytest.raises(EventConflictError):
        store.append_many(
            [
                make_draft(content="must roll back"),
                make_draft(event_id=duplicate_id, content="conflict"),
            ]
        )

    assert store.latest_sequence(RUN_ID) == 1
    assert store.pending_outbox_count() == 1
    store.close()


def test_append_many_deduplicates_repeated_id_inside_same_batch(tmp_path) -> None:
    store = SQLiteEventStore(tmp_path / "events.sqlite3")
    draft = make_draft(event_id=uuid4())

    first, duplicate = store.append_many([draft, draft])

    assert first == duplicate
    assert first.sequence == 1
    assert store.latest_sequence(RUN_ID) == 1
    assert store.pending_outbox_count() == 1
    store.close()


def test_sequence_is_scoped_to_run_and_session_is_consistent(tmp_path) -> None:
    store = SQLiteEventStore(tmp_path / "events.sqlite3")
    another_run = uuid4()

    first = store.append(make_draft())
    other = store.append(make_draft(run_id=another_run, session_id=uuid4()))
    second = store.append(make_draft(content="next"))

    assert (first.sequence, other.sequence, second.sequence) == (1, 1, 2)
    store.close()


def test_list_events_supports_cursor_pagination(tmp_path) -> None:
    store = SQLiteEventStore(tmp_path / "events.sqlite3")
    store.append_many([make_draft(content=f"chunk-{index}") for index in range(5)])

    first_page = store.list_events(RUN_ID, limit=2)
    second_page = store.list_events(RUN_ID, after_sequence=2, limit=2)
    final_page = store.list_events(RUN_ID, after_sequence=4)

    assert [event.sequence for event in first_page] == [1, 2]
    assert [event.sequence for event in second_page] == [3, 4]
    assert [event.sequence for event in final_page] == [5]
    assert store.list_events(RUN_ID, after_sequence=5) == ()
    store.close()


@pytest.mark.parametrize(
    ("after_sequence", "limit"),
    [(-1, 10), (True, 10), (1.5, 10), (0, 0), (0, 1001), (0, True)],
)
def test_list_events_rejects_invalid_pagination(tmp_path, after_sequence, limit) -> None:
    store = SQLiteEventStore(tmp_path / "events.sqlite3")
    with pytest.raises(ValueError):
        store.list_events(RUN_ID, after_sequence=after_sequence, limit=limit)
    store.close()


def test_concurrent_appends_allocate_unique_contiguous_sequences(tmp_path) -> None:
    database = tmp_path / "events.sqlite3"
    stores = [SQLiteEventStore(database), SQLiteEventStore(database)]
    drafts = [make_draft(event_id=uuid4(), content=f"event-{index}") for index in range(32)]

    def append(index: int) -> int:
        return stores[index % len(stores)].append(drafts[index]).sequence

    with ThreadPoolExecutor(max_workers=8) as executor:
        sequences = list(executor.map(append, range(len(drafts))))

    assert sorted(sequences) == list(range(1, len(drafts) + 1))
    assert stores[0].latest_sequence(RUN_ID) == len(drafts)
    assert len(stores[0].list_events(RUN_ID, limit=100)) == len(drafts)
    for store in stores:
        store.close()


def test_committed_outbox_survives_store_reopen_before_publish(tmp_path) -> None:
    database = tmp_path / "events.sqlite3"
    first_store = SQLiteEventStore(database)
    event = first_store.append(make_draft())
    assert first_store.pending_outbox_count() == 1
    first_store.close()

    reopened_store = SQLiteEventStore(database)
    delivered = []
    publisher = OutboxPublisher(reopened_store, lambda item: delivered.append(item.event_id))

    result = publisher.publish_once(now=future_now())

    assert result.claimed == 1
    assert result.published == 1
    assert result.retried == 0
    assert delivered == [event.event_id]
    assert reopened_store.pending_outbox_count() == 0
    assert reopened_store.get_outbox_status(event.event_id).published_at is not None
    reopened_store.close()


def test_claim_is_exclusive_until_lease_expires(tmp_path) -> None:
    store = SQLiteEventStore(tmp_path / "events.sqlite3")
    store.append(make_draft())
    now = future_now()

    first = store.claim_outbox("worker-a", now=now, lease_seconds=10)
    second = store.claim_outbox("worker-b", now=now + timedelta(seconds=5))

    assert len(first) == 1
    assert second == ()
    assert first[0].attempts == 1
    assert first[0].worker_id == "worker-a"
    store.close()


def test_expired_lease_can_be_reclaimed_with_a_new_fencing_token(tmp_path) -> None:
    store = SQLiteEventStore(tmp_path / "events.sqlite3")
    event = store.append(make_draft())
    now = future_now()

    first = store.claim_outbox("worker-a", now=now, lease_seconds=5)[0]
    second = store.claim_outbox(
        "worker-b",
        now=now + timedelta(seconds=6),
        lease_seconds=5,
    )[0]

    assert second.event == event
    assert second.attempts == 2
    assert second.lease_token != first.lease_token
    assert second.worker_id == "worker-b"
    store.close()


def test_stale_worker_cannot_ack_after_lease_was_reclaimed(tmp_path) -> None:
    store = SQLiteEventStore(tmp_path / "events.sqlite3")
    event = store.append(make_draft())
    now = future_now()

    first = store.claim_outbox("worker-a", now=now, lease_seconds=5)[0]
    second = store.claim_outbox(
        "worker-b",
        now=now + timedelta(seconds=6),
        lease_seconds=5,
    )[0]

    with pytest.raises(OutboxLeaseLostError):
        store.mark_published(event.event_id, first.lease_token)

    assert store.mark_published(event.event_id, second.lease_token) is True
    assert store.pending_outbox_count() == 0
    store.close()


def test_mark_published_is_idempotent_after_success(tmp_path) -> None:
    store = SQLiteEventStore(tmp_path / "events.sqlite3")
    event = store.append(make_draft())
    claim = store.claim_outbox("worker-a", now=future_now())[0]

    assert store.mark_published(event.event_id, claim.lease_token) is True
    assert store.mark_published(event.event_id, claim.lease_token) is False
    store.close()


def test_retry_releases_lease_and_respects_available_at(tmp_path) -> None:
    store = SQLiteEventStore(tmp_path / "events.sqlite3")
    event = store.append(make_draft())
    now = future_now()
    claim = store.claim_outbox("worker-a", now=now)[0]
    retry_at = now + timedelta(seconds=20)

    assert store.retry_outbox(
        event.event_id,
        claim.lease_token,
        available_at=retry_at,
        error_code="transport_unavailable",
    )
    status = store.get_outbox_status(event.event_id)

    assert status.attempts == 1
    assert status.last_error_code == "transport_unavailable"
    assert status.locked_by is None
    assert store.claim_outbox("worker-b", now=retry_at - timedelta(seconds=1)) == ()
    next_claim = store.claim_outbox("worker-b", now=retry_at)
    assert len(next_claim) == 1
    assert next_claim[0].attempts == 2
    store.close()


def test_retry_rejects_invalid_error_code(tmp_path) -> None:
    store = SQLiteEventStore(tmp_path / "events.sqlite3")
    event = store.append(make_draft())
    claim = store.claim_outbox("worker-a", now=future_now())[0]

    with pytest.raises(ValueError):
        store.retry_outbox(
            event.event_id,
            claim.lease_token,
            available_at=future_now(),
            error_code="Transport Error",
        )
    store.close()


def test_publisher_marks_successful_delivery(tmp_path) -> None:
    store = SQLiteEventStore(tmp_path / "events.sqlite3")
    event = store.append(make_draft())
    delivered = []
    publisher = OutboxPublisher(
        store,
        lambda item: delivered.append(item.event_id),
        worker_id="publisher-1",
    )

    result = publisher.publish_once(now=future_now())

    assert delivered == [event.event_id]
    assert (result.claimed, result.published, result.retried) == (1, 1, 0)
    assert store.pending_outbox_count() == 0
    store.close()


def test_publisher_schedules_exponential_retry_without_persisting_exception_text(
    tmp_path,
) -> None:
    store = SQLiteEventStore(tmp_path / "events.sqlite3")
    event = store.append(make_draft())

    def fail(_: object) -> None:
        raise RuntimeError("sensitive token must not be persisted")

    publisher = OutboxPublisher(
        store,
        fail,
        worker_id="publisher-failing",
        base_retry_delay_seconds=3,
        max_retry_delay_seconds=12,
    )
    now = future_now()
    result = publisher.publish_once(now=now)
    status = store.get_outbox_status(event.event_id)

    assert (result.claimed, result.published, result.retried) == (1, 0, 1)
    assert status.attempts == 1
    assert status.last_error_code == "publish_failed"
    assert status.available_at == now + timedelta(seconds=3)
    assert "sensitive token" not in repr(status)
    store.close()


def test_publisher_continues_after_one_event_fails(tmp_path) -> None:
    store = SQLiteEventStore(tmp_path / "events.sqlite3")
    events = store.append_many([make_draft(content="first"), make_draft(content="second")])
    delivered = []

    def publish(event) -> None:
        if event.event_id == events[0].event_id:
            raise RuntimeError("temporary transport failure")
        delivered.append(event.event_id)

    publisher = OutboxPublisher(store, publish)
    result = publisher.publish_once(now=future_now())

    assert result.claimed == 2
    assert result.published == 1
    assert result.retried == 1
    assert delivered == [events[1].event_id]
    assert store.pending_outbox_count() == 1
    store.close()


def test_publish_then_crash_before_ack_causes_safe_duplicate_delivery(tmp_path) -> None:
    store = SQLiteEventStore(tmp_path / "events.sqlite3")
    event = store.append(make_draft())
    now = future_now()
    delivered_event_ids = []

    first_claim = store.claim_outbox("worker-a", now=now, lease_seconds=5)[0]
    delivered_event_ids.append(first_claim.event.event_id)
    # 模拟发布成功后进程崩溃：没有调用 mark_published。

    second_claim = store.claim_outbox(
        "worker-b",
        now=now + timedelta(seconds=6),
        lease_seconds=5,
    )[0]
    delivered_event_ids.append(second_claim.event.event_id)
    store.mark_published(event.event_id, second_claim.lease_token)

    assert delivered_event_ids == [event.event_id, event.event_id]
    assert store.latest_sequence(RUN_ID) == 1
    assert store.pending_outbox_count() == 0
    store.close()


def test_claimed_events_are_returned_in_run_sequence_order(tmp_path) -> None:
    store = SQLiteEventStore(tmp_path / "events.sqlite3")
    events = store.append_many([make_draft(content=f"chunk-{i}") for i in range(3)])

    claimed = store.claim_outbox("worker-a", now=future_now(), limit=3)

    assert [item.event.event_id for item in claimed] == [event.event_id for event in events]
    assert [item.event.sequence for item in claimed] == [1, 2, 3]
    store.close()


def test_draft_rejects_mismatched_event_payload() -> None:
    with pytest.raises(ValidationError):
        RuntimeEventDraft(
            run_id=RUN_ID,
            session_id=SESSION_ID,
            type=RuntimeEventType.RUN_STARTED,
            data=AssistantDeltaData(
                response_id=RESPONSE_ID,
                chunk_index=0,
                content="not a run started payload",
            ),
            state_revision=1,
        )


def test_store_rejects_operations_after_close(tmp_path) -> None:
    store = SQLiteEventStore(tmp_path / "events.sqlite3")
    store.close()

    with pytest.raises(RuntimeError, match="已关闭"):
        store.latest_sequence(RUN_ID)
