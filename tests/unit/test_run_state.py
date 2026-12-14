"""运行任务状态模型与状态机的单元测试。"""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID, uuid4

import pytest
from pydantic import ValidationError

from forge.models import (
    PlanStepStatus,
    ResumeValidation,
    RunBudget,
    RunFailure,
    RunPlan,
    RunPlanStep,
    RunState,
    RunStatus,
    TokenUsage,
)

# 固定时间线用于验证状态迁移和时间戳约束，避免测试依赖系统当前时间。
CREATED = datetime(2026, 12, 11, 10, 0, tzinfo=UTC)
STARTED = CREATED + timedelta(seconds=1)
LATER = CREATED + timedelta(seconds=2)
# 固定 UUID 让测试数据稳定、可读，并避免随机值掩盖对象之间的关联关系。
SESSION_ID = UUID("00000000-0000-0000-0000-000000000001")
TOOL_CALL_ID = UUID("00000000-0000-0000-0000-000000000002")
INPUT_ID = UUID("00000000-0000-0000-0000-000000000003")


def make_budget(**overrides: object) -> RunBudget:
    values: dict[str, object] = {
        "max_model_steps": 20,
        "max_runtime_seconds": 1800,
        "max_tool_calls": 100,
        "max_concurrent_tools": 2,
        "max_tool_output_bytes": 1_000_000,
    }
    values.update(overrides)
    return RunBudget.model_validate(values)


def make_state(**overrides: object) -> RunState:
    values: dict[str, object] = {
        "session_id": SESSION_ID,
        "budget": make_budget(),
        "created_at": CREATED,
        "updated_at": CREATED,
    }
    values.update(overrides)
    return RunState.model_validate(values)


def start_state() -> RunState:
    return make_state().transition(RunStatus.RUNNING, at=STARTED)


def test_run_state_starts_queued_with_explicit_budget() -> None:
    state = make_state()

    assert state.status == RunStatus.QUEUED
    assert state.revision == 0
    assert state.message_cursor == 0
    assert state.checkpoint_seq == 0
    assert state.token_usage.input_tokens is None
    assert state.token_usage.output_tokens is None
    assert state.started_at is None
    assert state.finished_at is None


def test_run_state_requires_explicit_budget() -> None:
    with pytest.raises(ValidationError):
        RunState(session_id=SESSION_ID)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("max_model_steps", 0),
        ("max_runtime_seconds", 0),
        ("max_tool_calls", 0),
        ("max_concurrent_tools", 0),
        ("max_tool_output_bytes", 0),
        ("max_model_steps", True),
    ],
)
def test_run_budget_rejects_invalid_limits(field: str, value: object) -> None:
    with pytest.raises(ValidationError):
        make_budget(**{field: value})


def test_run_budget_accepts_optional_token_and_cost_limits() -> None:
    budget = make_budget(
        max_input_tokens=50_000,
        max_output_tokens=8_000,
        max_estimated_cost_usd=Decimal("2.50"),
    )

    assert budget.max_input_tokens == 50_000
    assert budget.max_output_tokens == 8_000
    assert budget.max_estimated_cost_usd == Decimal("2.50")


@pytest.mark.parametrize("value", [Decimal("-0.01"), Decimal("NaN"), Decimal("Infinity")])
def test_run_budget_rejects_invalid_cost_limit(value: Decimal) -> None:
    with pytest.raises(ValidationError):
        make_budget(max_estimated_cost_usd=value)


def test_run_plan_is_immutable_and_rejects_duplicate_step_ids() -> None:
    step_id = uuid4()
    step = RunPlanStep(id=step_id, title="检查测试")
    plan = RunPlan(goal="完成并验证任务", steps=(step,))

    assert plan.steps[0].status == PlanStepStatus.PENDING
    with pytest.raises(ValidationError):
        RunPlan(
            goal="重复步骤",
            steps=(
                RunPlanStep(id=step_id, title="第一步"),
                RunPlanStep(id=step_id, title="第二步"),
            ),
        )


def test_run_state_serializes_and_round_trips_as_json() -> None:
    state = make_state(
        plan=RunPlan(
            goal="修复并验证代码",
            steps=(RunPlanStep(title="运行测试"),),
        ),
        retry_of_run_id=uuid4(),
    )

    restored = RunState.model_validate_json(state.model_dump_json())

    assert restored == state
    assert restored.model_dump(mode="json")["status"] == "queued"
    assert restored.model_dump(mode="json")["schema_version"] == 1


def test_run_state_preserves_partial_token_usage_across_json_round_trip() -> None:
    # 未知的输出计数必须在持久化往返后继续保持未知，不能被当作零。
    usage = TokenUsage(input_tokens=1200)
    state = make_state(token_usage=usage)

    restored = RunState.model_validate_json(state.model_dump_json())

    assert restored.token_usage == usage
    assert restored.token_usage.input_tokens == 1200
    assert restored.token_usage.output_tokens is None


def test_queued_run_can_start_and_records_first_start_time() -> None:
    state = make_state().transition(RunStatus.RUNNING, at=STARTED)

    assert state.status == RunStatus.RUNNING
    assert state.started_at == STARTED
    assert state.updated_at == STARTED
    assert state.revision == 1


def test_queued_run_cannot_skip_directly_to_completed() -> None:
    with pytest.raises(ValueError, match="不允许状态迁移"):
        make_state().transition(RunStatus.COMPLETED, at=STARTED)


def test_running_run_can_wait_for_approval() -> None:
    state = start_state().transition(
        RunStatus.WAITING_FOR_APPROVAL,
        at=LATER,
        pending_approval_ids=(TOOL_CALL_ID,),
    )

    assert state.status == RunStatus.WAITING_FOR_APPROVAL
    assert state.pending_approvals == (TOOL_CALL_ID,)
    assert state.started_at == STARTED


def test_waiting_for_approval_requires_at_least_one_call() -> None:
    with pytest.raises(ValueError, match="必须提供待审批"):
        start_state().transition(RunStatus.WAITING_FOR_APPROVAL, at=LATER)


def test_waiting_for_approval_rejects_duplicate_call_ids() -> None:
    with pytest.raises(ValueError, match="不能重复"):
        start_state().transition(
            RunStatus.WAITING_FOR_APPROVAL,
            at=LATER,
            pending_approval_ids=(TOOL_CALL_ID, TOOL_CALL_ID),
        )


def test_approvals_are_resolved_one_at_a_time() -> None:
    second_call_id = uuid4()
    waiting = start_state().transition(
        RunStatus.WAITING_FOR_APPROVAL,
        at=LATER,
        pending_approval_ids=(TOOL_CALL_ID, second_call_id),
    )

    still_waiting = waiting.resolve_approval(TOOL_CALL_ID, at=LATER + timedelta(seconds=1))
    resumed = still_waiting.resolve_approval(
        second_call_id,
        at=LATER + timedelta(seconds=2),
    )

    assert still_waiting.status == RunStatus.WAITING_FOR_APPROVAL
    assert still_waiting.pending_approvals == (second_call_id,)
    assert resumed.status == RunStatus.RUNNING
    assert resumed.pending_approvals == ()
    assert resumed.revision == waiting.revision + 2


def test_unknown_approval_cannot_resume_run() -> None:
    waiting = start_state().transition(
        RunStatus.WAITING_FOR_APPROVAL,
        at=LATER,
        pending_approval_ids=(TOOL_CALL_ID,),
    )

    with pytest.raises(ValueError, match="不属于"):
        waiting.resolve_approval(uuid4(), at=LATER + timedelta(seconds=1))


def test_running_run_can_wait_for_user_input() -> None:
    waiting = start_state().transition(
        RunStatus.WAITING_FOR_INPUT,
        at=LATER,
        pending_input_id=INPUT_ID,
    )

    assert waiting.status == RunStatus.WAITING_FOR_INPUT
    assert waiting.pending_input_id == INPUT_ID


def test_waiting_for_input_requires_request_id() -> None:
    with pytest.raises(ValueError, match="pending_input_id"):
        start_state().transition(RunStatus.WAITING_FOR_INPUT, at=LATER)


def test_user_input_advances_cursor_and_resumes_run() -> None:
    waiting = start_state().transition(
        RunStatus.WAITING_FOR_INPUT,
        at=LATER,
        pending_input_id=INPUT_ID,
    )
    resumed = waiting.provide_input(7, at=LATER + timedelta(seconds=1))

    assert resumed.status == RunStatus.RUNNING
    assert resumed.pending_input_id is None
    assert resumed.message_cursor == 7


def test_message_cursor_must_increase() -> None:
    state = make_state(message_cursor=4)

    with pytest.raises(ValueError, match="严格递增"):
        state.advance_message_cursor(4, at=LATER)


def test_checkpoint_sequence_is_monotonic() -> None:
    state = start_state()
    first = state.record_checkpoint(at=LATER)
    second = first.record_checkpoint(at=LATER + timedelta(seconds=1))

    assert first.checkpoint_seq == 1
    assert second.checkpoint_seq == 2
    assert second.revision == state.revision + 2


def test_queued_run_cannot_record_checkpoint() -> None:
    with pytest.raises(ValueError, match="不允许创建检查点"):
        make_state().record_checkpoint(at=LATER)


def test_queued_run_can_be_cancelled_without_starting() -> None:
    cancelled = make_state().transition(RunStatus.CANCELLED, at=STARTED)

    assert cancelled.status == RunStatus.CANCELLED
    assert cancelled.started_at is None
    assert cancelled.finished_at == STARTED
    assert cancelled.cancel_requested_at == STARTED


def test_running_run_must_enter_cancelling_before_cancelled() -> None:
    running = start_state()
    cancelling = running.transition(RunStatus.CANCELLING, at=LATER)
    cancelled = cancelling.transition(
        RunStatus.CANCELLED,
        at=LATER + timedelta(seconds=1),
    )

    assert cancelling.status == RunStatus.CANCELLING
    assert cancelling.cancel_requested_at == LATER
    assert cancelled.status == RunStatus.CANCELLED
    assert cancelled.finished_at == LATER + timedelta(seconds=1)


def test_running_run_can_complete() -> None:
    completed = start_state().transition(RunStatus.COMPLETED, at=LATER)

    assert completed.status == RunStatus.COMPLETED
    assert completed.finished_at == LATER


def test_failed_run_requires_structured_failure() -> None:
    with pytest.raises(ValueError, match="必须提供 failure"):
        start_state().transition(RunStatus.FAILED, at=LATER)

    failed = start_state().transition(
        RunStatus.FAILED,
        at=LATER,
        failure=RunFailure(code="provider_error", message="模型服务暂时不可用"),
    )
    assert failed.status == RunStatus.FAILED
    assert failed.failure is not None
    assert failed.failure.code == "provider_error"


def test_running_run_can_be_marked_interrupted() -> None:
    interrupted = start_state().transition(RunStatus.INTERRUPTED, at=LATER)

    assert interrupted.status == RunStatus.INTERRUPTED
    assert interrupted.last_interrupted_at == LATER
    assert interrupted.finished_at is None


def test_interrupted_run_cannot_resume_without_all_recovery_checks() -> None:
    interrupted = start_state().transition(RunStatus.INTERRUPTED, at=LATER)
    validation = ResumeValidation(
        checkpoint_verified=True,
        tool_calls_reconciled=False,
        budget_available=True,
    )

    with pytest.raises(ValueError, match="tool_calls_reconciled"):
        interrupted.resume(validation, at=LATER + timedelta(seconds=1))


@pytest.mark.parametrize(
    "validation",
    [
        ResumeValidation(
            checkpoint_verified=False,
            tool_calls_reconciled=True,
            budget_available=True,
        ),
        ResumeValidation(
            checkpoint_verified=True,
            tool_calls_reconciled=False,
            budget_available=True,
        ),
        ResumeValidation(
            checkpoint_verified=True,
            tool_calls_reconciled=True,
            budget_available=False,
        ),
    ],
)
def test_each_failed_recovery_check_blocks_resume(validation: ResumeValidation) -> None:
    interrupted = start_state().transition(RunStatus.INTERRUPTED, at=LATER)

    with pytest.raises(ValueError, match="恢复校验未通过"):
        interrupted.resume(validation, at=LATER + timedelta(seconds=1))


def test_interrupted_run_resumes_to_queue_only_after_validation() -> None:
    interrupted = start_state().record_checkpoint(at=LATER).transition(
        RunStatus.INTERRUPTED,
        at=LATER + timedelta(seconds=1),
    )
    resumed = interrupted.resume(
        ResumeValidation(
            checkpoint_verified=True,
            tool_calls_reconciled=True,
            budget_available=True,
        ),
        at=LATER + timedelta(seconds=2),
    )

    assert resumed.status == RunStatus.QUEUED
    assert resumed.resume_count == 1
    assert resumed.checkpoint_seq == 1
    assert resumed.started_at == STARTED
    assert resumed.last_interrupted_at == LATER + timedelta(seconds=1)
    assert resumed.pending_approvals == ()
    assert resumed.pending_input_id is None
    assert resumed.failure is None


def test_interrupted_run_cannot_be_requeued_with_generic_transition() -> None:
    interrupted = start_state().transition(RunStatus.INTERRUPTED, at=LATER)

    with pytest.raises(ValueError, match="不允许状态迁移"):
        interrupted.transition(RunStatus.QUEUED, at=LATER + timedelta(seconds=1))


def test_unrecoverable_interrupted_run_can_fail() -> None:
    interrupted = start_state().transition(RunStatus.INTERRUPTED, at=LATER)
    failed = interrupted.transition(
        RunStatus.FAILED,
        at=LATER + timedelta(seconds=1),
        failure=RunFailure(
            code="recovery_failed",
            message="最近的检查点无法通过完整性校验",
        ),
    )

    assert failed.status == RunStatus.FAILED
    assert failed.failure is not None
    assert failed.failure.code == "recovery_failed"


def test_terminal_run_cannot_transition_again() -> None:
    completed = start_state().transition(RunStatus.COMPLETED, at=LATER)

    with pytest.raises(ValueError, match="不允许状态迁移"):
        completed.transition(RunStatus.RUNNING, at=LATER + timedelta(seconds=1))


def test_state_timestamps_are_normalized_to_utc() -> None:
    local_created = datetime.fromisoformat("2026-12-11T18:00:00+08:00")
    state = make_state(created_at=local_created)
    transitioned = state.transition(RunStatus.RUNNING, at=local_created + timedelta(hours=1))

    assert state.created_at == CREATED
    assert state.created_at.tzinfo == UTC
    assert transitioned.started_at == transitioned.updated_at
    assert transitioned.updated_at == local_created.astimezone(UTC) + timedelta(hours=1)


def test_state_rejects_time_travel() -> None:
    state = start_state()

    with pytest.raises(ValueError, match="不能早于"):
        state.transition(RunStatus.COMPLETED, at=CREATED)
    with pytest.raises(ValueError, match="at 必须包含时区信息"):
        make_state().transition(RunStatus.RUNNING, at=datetime(2026, 12, 12, 18, 0))


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        (
            {
                "status": RunStatus.CANCELLED,
                "cancel_requested_at": CREATED - timedelta(seconds=1),
                "finished_at": STARTED,
                "updated_at": STARTED,
            },
            "不能早于 created_at",
        ),
        (
            {
                "status": RunStatus.CANCELLING,
                "started_at": STARTED,
                "cancel_requested_at": CREATED,
                "updated_at": LATER,
            },
            "不能早于 started_at",
        ),
        (
            {
                "status": RunStatus.CANCELLING,
                "started_at": STARTED,
                "cancel_requested_at": LATER,
                "updated_at": STARTED,
            },
            "不能晚于 updated_at",
        ),
        (
            {
                "status": RunStatus.CANCELLED,
                "started_at": STARTED,
                "cancel_requested_at": LATER + timedelta(seconds=1),
                "finished_at": LATER,
                "updated_at": LATER + timedelta(seconds=1),
            },
            "不能晚于 finished_at",
        ),
    ],
)
def test_cancel_requested_at_must_fit_run_lifecycle(
    overrides: dict[str, object],
    message: str,
) -> None:
    with pytest.raises(ValidationError, match=message):
        make_state(**overrides)


def test_state_rejects_inconsistent_waiting_snapshot() -> None:
    with pytest.raises(ValidationError, match="pending_input_id"):
        make_state(status=RunStatus.WAITING_FOR_INPUT, started_at=STARTED)


def test_state_rejects_finished_timestamp_for_non_terminal_status() -> None:
    with pytest.raises(ValidationError, match="非终态"):
        make_state(finished_at=STARTED, updated_at=STARTED)


def test_retry_run_must_have_a_distinct_run_id() -> None:
    run_id = uuid4()

    with pytest.raises(ValidationError, match="不能指向自身"):
        make_state(run_id=run_id, retry_of_run_id=run_id)


def test_record_model_step_reserves_requested_tool_call_budget() -> None:
    running = start_state()
    updated = running.record_model_step(
        TokenUsage(input_tokens=10, output_tokens=4),
        tool_call_count=3,
        at=LATER,
    )

    assert updated.step_count == 1
    assert updated.tool_call_count == 3
    assert updated.token_usage == TokenUsage(input_tokens=10, output_tokens=4)


def test_record_model_step_rejects_tool_call_budget_overrun() -> None:
    running = start_state()
    limited = running.model_copy(
        update={"budget": make_budget(max_tool_calls=2)}
    )

    with pytest.raises(ValueError, match="工具调用数量超过预算上限"):
        limited.record_model_step(None, tool_call_count=3, at=LATER)


def test_record_model_step_rejects_boolean_tool_call_count() -> None:
    with pytest.raises(ValueError, match="非负整数"):
        start_state().record_model_step(None, tool_call_count=True, at=LATER)


def test_record_tool_results_advances_only_after_calls_are_reserved() -> None:
    running = start_state().record_model_step(None, tool_call_count=2, at=LATER)
    updated = running.record_tool_results(1, at=LATER + timedelta(seconds=1))

    assert updated.tool_call_count == 2
    assert updated.tool_result_count == 1
    assert updated.revision == running.revision + 1


def test_record_tool_results_cannot_exceed_reserved_calls() -> None:
    running = start_state().record_model_step(None, tool_call_count=1, at=LATER)

    with pytest.raises(ValueError, match="不能超过已预留"):
        running.record_tool_results(2, at=LATER + timedelta(seconds=1))


def test_run_state_rejects_more_results_than_reserved_tool_calls() -> None:
    with pytest.raises(ValidationError, match="不能超过 tool_call_count"):
        make_state(tool_call_count=1, tool_result_count=2)
