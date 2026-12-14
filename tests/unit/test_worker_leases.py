"""Worker 心跳、运行租约、fencing 与失联任务回收测试。"""

import asyncio
import sqlite3
from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest

from forge.events import RunInterruptedData, RunStartedData, RuntimeEventType
from forge.models import Message, MessageRole, RunBudget, RunState, RunStatus
from forge.persistence import (
    RunConflictError,
    RunLeaseConflictError,
    RunLeaseLostError,
    RuntimeEventDraft,
    SQLiteEventStore,
    SQLiteRuntimeStore,
    WorkerLeaseConflictError,
    WorkerLeaseLostError,
)
from forge.runtime import WorkerLeaseReaper

CREATED = datetime(2026, 12, 14, 8, 0, tzinfo=UTC)
STARTED = CREATED + timedelta(seconds=1)
SESSION_ID = UUID("00000000-0000-0000-0000-000000000022")


@pytest.fixture
def stores(tmp_path):
    event_store = SQLiteEventStore(tmp_path / "worker-leases.db")
    runtime_store = SQLiteRuntimeStore(event_store)
    yield runtime_store, event_store
    event_store.close()


def make_state() -> RunState:
    return RunState(
        session_id=SESSION_ID,
        budget=RunBudget(
            max_model_steps=5,
            max_runtime_seconds=120,
            max_tool_calls=10,
            max_concurrent_tools=2,
            max_tool_output_bytes=1024,
        ),
        created_at=CREATED,
        updated_at=CREATED,
    )


def start_claimed_run(store: SQLiteRuntimeStore, *, lease_seconds: float = 10.0):
    queued = make_state()
    store.create_run(queued)
    worker = store.register_worker(
        "worker-a",
        lease_seconds=lease_seconds,
        now=CREATED,
    )
    lease = store.claim_run(
        queued.run_id,
        worker.worker_id,
        worker.lease_token,
        now=CREATED,
    )
    running = queued.transition(RunStatus.RUNNING, at=STARTED)
    user_message = Message(
        role=MessageRole.USER,
        content="继续执行任务",
        created_at=STARTED,
    )
    started_event = RuntimeEventDraft(
        run_id=queued.run_id,
        session_id=queued.session_id,
        type=RuntimeEventType.RUN_STARTED,
        created_at=STARTED,
        state_revision=running.revision,
        data=RunStartedData(started_at=STARTED),
    )
    committed, _, _ = store.commit_run_update(
        running,
        expected_revision=queued.revision,
        messages=(user_message,),
        events=(started_event,),
        expected_session_sequence=0,
        lease_token=lease.lease_token,
        lease_at=STARTED,
    )
    return committed, worker, lease


def test_worker_schema_migration_is_idempotent(tmp_path) -> None:
    database = tmp_path / "migration.db"
    first = SQLiteEventStore(database)
    SQLiteRuntimeStore(first)
    first.close()

    second = SQLiteEventStore(database)
    SQLiteRuntimeStore(second)
    second.close()

    with sqlite3.connect(database) as connection:
        versions = connection.execute(
            "SELECT version FROM runtime_store_schema_migrations ORDER BY version"
        ).fetchall()
        tables = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
    assert versions == [(1,), (2,), (3,), (4,), (5,), (6,), (7,)]
    assert {"runtime_workers", "runtime_run_leases"} <= tables
    assert {
        "workspace_change_reviews",
        "workspace_change_review_verifications",
        "workspace_registrations",
    } <= tables


def test_worker_registration_rejects_duplicate_live_identity(stores) -> None:
    store, _ = stores
    worker = store.register_worker("worker-a", lease_seconds=10, now=CREATED)

    with pytest.raises(WorkerLeaseConflictError):
        store.register_worker(
            "worker-a",
            lease_seconds=10,
            now=CREATED + timedelta(seconds=1),
        )

    assert worker.expires_at == CREATED + timedelta(seconds=10)


def test_expired_worker_can_register_again_with_a_new_fencing_token(stores) -> None:
    store, _ = stores
    first = store.register_worker("worker-a", lease_seconds=2, now=CREATED)
    second = store.register_worker(
        "worker-a",
        lease_seconds=2,
        now=CREATED + timedelta(seconds=2),
    )

    assert second.lease_token != first.lease_token
    assert second.registered_at == CREATED + timedelta(seconds=2)


def test_heartbeat_extends_worker_and_all_run_leases(stores) -> None:
    store, _ = stores
    _, worker, run_lease = start_claimed_run(store, lease_seconds=5)

    renewed = store.heartbeat_worker(
        worker.worker_id,
        worker.lease_token,
        lease_seconds=8,
        now=CREATED + timedelta(seconds=2),
    )
    stored_run_lease = store.get_run_lease(run_lease.run_id)

    assert renewed.expires_at == CREATED + timedelta(seconds=10)
    assert stored_run_lease is not None
    assert stored_run_lease.expires_at == renewed.expires_at
    assert stored_run_lease.lease_token == run_lease.lease_token


def test_expired_worker_heartbeat_cannot_revive_old_lease(stores) -> None:
    store, _ = stores
    worker = store.register_worker("worker-a", lease_seconds=2, now=CREATED)

    with pytest.raises(WorkerLeaseLostError):
        store.heartbeat_worker(
            worker.worker_id,
            worker.lease_token,
            lease_seconds=10,
            now=CREATED + timedelta(seconds=2),
        )


def test_only_one_worker_can_claim_a_queued_run(stores) -> None:
    store, _ = stores
    queued = make_state()
    store.create_run(queued)
    first = store.register_worker("worker-a", lease_seconds=10, now=CREATED)
    second = store.register_worker(
        "worker-b",
        lease_seconds=10,
        now=CREATED + timedelta(milliseconds=1),
    )

    lease = store.claim_run(queued.run_id, first.worker_id, first.lease_token, now=CREATED)

    with pytest.raises(RunLeaseConflictError):
        store.claim_run(
            queued.run_id,
            second.worker_id,
            second.lease_token,
            now=CREATED + timedelta(seconds=1),
        )
    assert store.get_run_lease(queued.run_id) == lease


def test_worker_claim_requires_queued_state(stores) -> None:
    store, _ = stores
    running, worker, _ = start_claimed_run(store)

    with pytest.raises(RunConflictError, match="queued"):
        store.claim_run(
            running.run_id,
            worker.worker_id,
            worker.lease_token,
            now=STARTED + timedelta(seconds=1),
        )


def test_expired_lease_reaper_atomically_marks_run_interrupted(stores) -> None:
    store, event_store = stores
    running, _, lease = start_claimed_run(store, lease_seconds=2)
    expired_at = CREATED + timedelta(seconds=4)

    interrupted = store.reap_expired_runs(now=expired_at)

    assert len(interrupted) == 1
    assert interrupted[0].run_id == running.run_id
    assert interrupted[0].status == RunStatus.INTERRUPTED
    assert interrupted[0].revision == running.revision + 1
    assert interrupted[0].last_interrupted_at == expired_at
    assert store.get_run(running.run_id) == interrupted[0]
    expired_lease = store.get_run_lease(running.run_id)
    assert expired_lease is not None
    assert expired_lease.expires_at <= expired_at

    events = event_store.list_events(running.run_id)
    assert [event.type for event in events] == [
        RuntimeEventType.RUN_STARTED,
        RuntimeEventType.RUN_INTERRUPTED,
    ]
    assert isinstance(events[-1].data, RunInterruptedData)
    assert "租约过期" in events[-1].data.reason
    assert store.reap_expired_runs(now=expired_at + timedelta(seconds=1)) == ()


def test_worker_heartbeat_rejects_a_run_that_is_no_longer_running(stores) -> None:
    store, _ = stores
    running, worker, lease = start_claimed_run(store)
    interrupted_at = STARTED + timedelta(seconds=1)
    interrupted = running.transition(RunStatus.INTERRUPTED, at=interrupted_at)
    store.save_run(
        interrupted,
        expected_revision=running.revision,
        lease_token=lease.lease_token,
        lease_at=interrupted_at,
    )

    with pytest.raises(RunLeaseLostError):
        store.heartbeat_worker(
            worker.worker_id,
            worker.lease_token,
            lease_seconds=10,
            now=interrupted_at + timedelta(seconds=1),
            run_id=running.run_id,
            run_lease_token=lease.lease_token,
        )


def test_fencing_rejects_old_worker_after_lease_expiration(stores) -> None:
    store, _ = stores
    running, worker, lease = start_claimed_run(store, lease_seconds=2)
    later = CREATED + timedelta(seconds=4)
    new_worker = store.register_worker("worker-a", lease_seconds=10, now=later)

    next_state = running.record_model_step(None, at=later)
    with pytest.raises(RunLeaseLostError):
        store.commit_run_update(
            next_state,
            expected_revision=running.revision,
            lease_token=lease.lease_token,
            lease_at=later,
        )
    with pytest.raises(WorkerLeaseLostError):
        store.heartbeat_worker(
            worker.worker_id,
            worker.lease_token,
            lease_seconds=10,
            now=later,
        )
    assert store.get_run(running.run_id) == running
    assert new_worker.lease_token != worker.lease_token


def test_missing_fencing_token_cannot_write_a_claimed_run(stores) -> None:
    store, _ = stores
    running, _, _ = start_claimed_run(store)

    next_state = running.record_model_step(None, at=STARTED + timedelta(seconds=1))
    with pytest.raises(RunLeaseLostError):
        store.commit_run_update(
            next_state,
            expected_revision=running.revision,
            lease_at=STARTED + timedelta(seconds=1),
        )
    expired_interruption = running.transition(
        RunStatus.INTERRUPTED,
        at=CREATED + timedelta(seconds=20),
    )
    with pytest.raises(RunLeaseLostError):
        store.commit_run_update(
            expired_interruption,
            expected_revision=running.revision,
            lease_at=CREATED + timedelta(seconds=20),
        )
    assert store.get_run(running.run_id) == running


def test_run_lease_generation_increments_after_reclaiming_queued_run(stores) -> None:
    store, _ = stores
    queued = make_state()
    store.create_run(queued)
    first_worker = store.register_worker("worker-a", lease_seconds=2, now=CREATED)
    first = store.claim_run(queued.run_id, "worker-a", first_worker.lease_token, now=CREATED)

    second_worker = store.register_worker(
        "worker-b",
        lease_seconds=10,
        now=CREATED + timedelta(seconds=2),
    )
    second = store.claim_run(
        queued.run_id,
        "worker-b",
        second_worker.lease_token,
        now=CREATED + timedelta(seconds=2),
    )

    assert second.generation == first.generation + 1
    assert second.lease_token != first.lease_token



def test_reaper_service_marks_legacy_running_run_without_a_lease(stores) -> None:
    store, _ = stores
    queued = make_state()
    store.create_run(queued)
    running = queued.transition(RunStatus.RUNNING, at=STARTED)
    store.save_run(running, expected_revision=queued.revision)
    reaper = WorkerLeaseReaper(
        store,
        clock=lambda: STARTED + timedelta(seconds=5),
    )

    recovered = reaper.reap_once()

    assert len(recovered) == 1
    assert recovered[0].run_id == queued.run_id
    assert recovered[0].status == RunStatus.INTERRUPTED


@pytest.mark.asyncio
async def test_reaper_background_loop_runs_until_stop_event(stores) -> None:
    store, _ = stores
    queued = make_state()
    store.create_run(queued)
    running = queued.transition(RunStatus.RUNNING, at=STARTED)
    store.save_run(running, expected_revision=queued.revision)
    reaper = WorkerLeaseReaper(
        store,
        interval_seconds=10,
        clock=lambda: STARTED + timedelta(seconds=5),
    )
    stop_event = asyncio.Event()
    asyncio.get_running_loop().call_soon(stop_event.set)

    await reaper.run(stop_event)

    assert store.get_run(queued.run_id).status == RunStatus.INTERRUPTED

def test_reaper_does_not_interrupt_queued_runs_without_a_worker_lease(stores) -> None:
    store, _ = stores
    queued = make_state()
    store.create_run(queued)

    assert store.reap_expired_runs(now=STARTED + timedelta(days=1)) == ()
    assert store.get_run(queued.run_id) == queued
