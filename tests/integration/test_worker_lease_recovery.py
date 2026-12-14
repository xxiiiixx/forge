"""模拟 Worker 进程消失、租约回收及 AgentRuntime 恢复的集成测试。"""

import asyncio
from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest

from forge.events import RunStartedData, RuntimeEventType
from forge.models import (
    FinishReason,
    Message,
    MessageRole,
    ModelResponse,
    RunBudget,
    RunState,
    RunStatus,
)
from forge.persistence import RuntimeEventDraft, SQLiteEventStore, SQLiteRuntimeStore
from forge.runtime import (
    AgentRuntime,
    RecoveryCoordinator,
    StopController,
    WorkerLeaseReaper,
)
from forge.tools import ToolDispatcher, ToolRegistry

CREATED = datetime(2026, 12, 14, 8, 0, tzinfo=UTC)
STARTED = CREATED + timedelta(seconds=1)
EXPIRED = CREATED + timedelta(seconds=5)
RECOVERED = CREATED + timedelta(seconds=6)
SESSION_ID = UUID("00000000-0000-0000-0000-000000000023")


class FinalAnswerAdapter:
    async def generate(self, *, messages, tools=()):
        assert messages[-1].role == MessageRole.USER
        return ModelResponse(
            message=Message(
                role=MessageRole.ASSISTANT,
                content="检测到 Worker 失联，任务已安全恢复。",
            ),
            finish_reason=FinishReason.END_TURN,
        )


def make_state() -> RunState:
    return RunState(
        session_id=SESSION_ID,
        budget=RunBudget(
            max_model_steps=5,
            max_runtime_seconds=120,
            max_tool_calls=10,
            max_concurrent_tools=1,
            max_tool_output_bytes=1024,
        ),
        created_at=CREATED,
        updated_at=CREATED,
    )



@pytest.mark.asyncio
async def test_live_worker_heartbeats_prevent_reaper_from_interrupting_long_model_call(
    tmp_path,
) -> None:
    event_store = SQLiteEventStore(tmp_path / "live-worker-heartbeat.db")
    store = SQLiteRuntimeStore(event_store)
    now = datetime.now(UTC)
    state = RunState(
        session_id=SESSION_ID,
        budget=RunBudget(
            max_model_steps=5,
            max_runtime_seconds=120,
            max_tool_calls=10,
            max_concurrent_tools=1,
            max_tool_output_bytes=1024,
        ),
        created_at=now,
        updated_at=now,
    )

    class SlowAdapter:
        async def generate(self, *, messages, tools=()):
            # 留出足够的租约余量，避免慢速 CI 在首次认领前触发误过期；
            # 模型请求仍明显长于心跳间隔，以验证后台续租确实持续运行。
            await asyncio.sleep(1.5)
            return ModelResponse(
                message=Message(role=MessageRole.ASSISTANT, content="仍然存活"),
                finish_reason=FinishReason.END_TURN,
            )

    controller = StopController(clock=lambda: datetime.now(UTC))
    dispatcher = ToolDispatcher(
        ToolRegistry(()),
        {},
        authorizer=lambda run, tool, call: False,
        stop_controller=controller,
    )
    runtime = AgentRuntime(
        SlowAdapter(),
        dispatcher,
        stop_controller=controller,
        runtime_store=store,
        clock=lambda: datetime.now(UTC),
        worker_id="live-worker",
        worker_lease_seconds=1.0,
        heartbeat_interval_seconds=0.1,
    )
    stop_event = asyncio.Event()
    reaper = WorkerLeaseReaper(
        store,
        interval_seconds=0.02,
        clock=lambda: datetime.now(UTC),
    )
    reaper_task = asyncio.create_task(reaper.run(stop_event))
    try:
        result = await runtime.run(
            state,
            [Message(role=MessageRole.USER, content="保持运行")],
        )
    finally:
        stop_event.set()
        await reaper_task

    assert result.state.status == RunStatus.COMPLETED
    assert store.get_run(state.run_id).status == RunStatus.COMPLETED
    assert all(
        event.type != RuntimeEventType.RUN_INTERRUPTED
        for event in event_store.list_events(state.run_id)
    )
    event_store.close()

@pytest.mark.asyncio
async def test_expired_worker_is_reaped_then_run_resumes_after_database_restart(
    tmp_path,
) -> None:
    database = tmp_path / "worker-crash-recovery.db"
    event_store = SQLiteEventStore(database)
    store = SQLiteRuntimeStore(event_store)
    queued = make_state()
    store.create_run(queued)

    crashed_worker = store.register_worker(
        "worker-that-crashed",
        lease_seconds=2,
        now=CREATED,
    )
    old_run_lease = store.claim_run(
        queued.run_id,
        crashed_worker.worker_id,
        crashed_worker.lease_token,
        now=CREATED,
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
        created_at=STARTED,
        state_revision=running.revision,
        data=RunStartedData(started_at=STARTED),
    )
    store.commit_run_update(
        running,
        expected_revision=queued.revision,
        messages=(user_message,),
        events=(started_event,),
        expected_session_sequence=0,
        lease_token=old_run_lease.lease_token,
        lease_at=STARTED,
    )
    event_store.close()

    # 模拟新进程打开同一数据库：旧 Worker 不再发送心跳。
    event_store = SQLiteEventStore(database)
    store = SQLiteRuntimeStore(event_store)
    reaped = store.reap_expired_runs(now=EXPIRED)

    assert len(reaped) == 1
    assert reaped[0].run_id == queued.run_id
    assert reaped[0].status == RunStatus.INTERRUPTED

    coordinator = RecoveryCoordinator(store, clock=lambda: RECOVERED)
    requeued = coordinator.resume(queued.run_id)
    assert requeued.status == RunStatus.QUEUED
    assert requeued.resume_count == 1

    controller = StopController(clock=lambda: RECOVERED)
    dispatcher = ToolDispatcher(
        ToolRegistry(()),
        {},
        authorizer=lambda state, tool, call: False,
        stop_controller=controller,
    )
    runtime = AgentRuntime(
        FinalAnswerAdapter(),
        dispatcher,
        stop_controller=controller,
        runtime_store=store,
        clock=lambda: RECOVERED,
        worker_id="recovery-worker",
        worker_lease_seconds=3,
        heartbeat_interval_seconds=1,
    )
    result = await runtime.resume(queued.run_id)

    assert result.state.status == RunStatus.COMPLETED
    assert result.state.resume_count == 1
    assert result.final_message is not None
    assert "安全恢复" in result.final_message.content
    new_run_lease = store.get_run_lease(queued.run_id)
    assert new_run_lease is not None
    assert new_run_lease.generation == old_run_lease.generation + 1
    assert new_run_lease.lease_token != old_run_lease.lease_token
    assert new_run_lease.expires_at == new_run_lease.heartbeat_at

    events = event_store.list_events(queued.run_id)
    assert [event.type for event in events] == [
        RuntimeEventType.RUN_STARTED,
        RuntimeEventType.RUN_INTERRUPTED,
        RuntimeEventType.RUN_STATUS_CHANGED,
        RuntimeEventType.RUN_STATUS_CHANGED,
        RuntimeEventType.RUN_COMPLETED,
    ]
    event_store.close()
