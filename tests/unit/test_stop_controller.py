"""运行停止控制器的预算、取消和边界行为测试。"""

from datetime import UTC, datetime, timedelta

import pytest

from forge.models import RunBudget, RunState, RunStatus, TokenUsage
from forge.runtime import StopController, StopReason, StopRequested

CREATED = datetime(2026, 12, 13, 10, 0, tzinfo=UTC)
STARTED = CREATED + timedelta(seconds=1)


def make_budget(**overrides: object) -> RunBudget:
    values: dict[str, object] = {
        "max_model_steps": 3,
        "max_runtime_seconds": 30,
        "max_tool_calls": 5,
        "max_concurrent_tools": 2,
        "max_tool_output_bytes": 4096,
    }
    values.update(overrides)
    return RunBudget.model_validate(values)


def make_state(**overrides: object) -> RunState:
    values: dict[str, object] = {
        "session_id": "00000000-0000-0000-0000-000000000001",
        "budget": make_budget(),
        "created_at": CREATED,
        "updated_at": CREATED,
    }
    values.update(overrides)
    return RunState.model_validate(values)


def running_state(**overrides: object) -> RunState:
    return make_state(**overrides).transition(RunStatus.RUNNING, at=STARTED)


class FakeClock:
    """由测试控制当前时间，不需要真实等待。"""

    def __init__(self, now: datetime) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


def test_model_call_is_allowed_below_step_limit() -> None:
    state = running_state(step_count=2)

    StopController(clock=FakeClock(STARTED + timedelta(seconds=1))).check_before_model_call(
        state
    )


def test_model_call_is_blocked_when_next_step_would_exceed_limit() -> None:
    state = running_state(step_count=3)

    with pytest.raises(StopRequested) as exc_info:
        StopController(clock=FakeClock(STARTED)).check_before_model_call(state)

    assert exc_info.value.reason == StopReason.BUDGET_EXHAUSTED
    assert exc_info.value.budget_name == "max_model_steps"
    assert exc_info.value.limit == 3
    assert exc_info.value.observed == 4


def test_tool_call_is_allowed_when_batch_fits_exactly_in_budget() -> None:
    state = running_state(tool_call_count=3)

    StopController(clock=FakeClock(STARTED)).check_before_tool_call(
        state,
        requested_count=2,
    )


def test_tool_call_batch_is_rejected_as_a_whole_when_it_exceeds_budget() -> None:
    state = running_state(tool_call_count=4)

    with pytest.raises(StopRequested) as exc_info:
        StopController(clock=FakeClock(STARTED)).check_before_tool_call(
            state,
            requested_count=2,
        )

    assert exc_info.value.reason == StopReason.BUDGET_EXHAUSTED
    assert exc_info.value.budget_name == "max_tool_calls"
    assert exc_info.value.limit == 5
    assert exc_info.value.observed == 6


@pytest.mark.parametrize("requested_count", [0, -1])
def test_tool_call_rejects_non_positive_batch_size(requested_count: int) -> None:
    with pytest.raises(ValueError, match="大于 0"):
        StopController().check_before_tool_call(make_state(), requested_count=requested_count)


@pytest.mark.parametrize("requested_count", [True, 1.5, "2"])
def test_tool_call_rejects_non_integer_batch_size(requested_count: object) -> None:
    with pytest.raises(TypeError, match="必须是整数"):
        StopController().check_before_tool_call(
            make_state(),
            requested_count=requested_count,  # type: ignore[arg-type]
        )


def test_runtime_is_allowed_before_time_limit() -> None:
    state = running_state()
    clock = FakeClock(STARTED + timedelta(seconds=29))

    StopController(clock=clock).check_runtime(state)


def test_runtime_is_blocked_at_time_limit() -> None:
    state = running_state()
    clock = FakeClock(STARTED + timedelta(seconds=30))

    with pytest.raises(StopRequested) as exc_info:
        StopController(clock=clock).check_runtime(state)

    assert exc_info.value.reason == StopReason.BUDGET_EXHAUSTED
    assert exc_info.value.budget_name == "max_runtime_seconds"
    assert exc_info.value.limit == 30
    assert exc_info.value.observed == 30


def test_runtime_check_does_not_charge_time_before_run_starts() -> None:
    StopController(clock=FakeClock(CREATED)).check_runtime(make_state())


def test_runtime_check_rejects_clock_without_timezone() -> None:
    state = running_state()
    naive_clock = FakeClock(datetime(2026, 12, 13, 10, 0, 2))

    with pytest.raises(ValueError, match="clock 必须包含时区"):
        StopController(clock=naive_clock).check_runtime(state)


def test_runtime_check_rejects_clock_earlier_than_run_start() -> None:
    state = running_state()
    clock = FakeClock(STARTED - timedelta(seconds=1))

    with pytest.raises(ValueError, match="不能早于运行 started_at"):
        StopController(clock=clock).check_runtime(state)


@pytest.mark.parametrize(
    "check",
    [
        lambda controller, state: controller.check_runtime(state),
        lambda controller, state: controller.check_before_model_call(state),
        lambda controller, state: controller.check_before_tool_call(state),
    ],
)
def test_cancellation_blocks_every_new_operation(check) -> None:
    cancelling = running_state().transition(RunStatus.CANCELLING, at=STARTED)
    controller = StopController(clock=FakeClock(STARTED))

    with pytest.raises(StopRequested) as exc_info:
        check(controller, cancelling)

    assert exc_info.value.reason == StopReason.CANCELLED
    assert exc_info.value.budget_name is None


def test_cancellation_takes_precedence_over_exhausted_budgets() -> None:
    cancelling = running_state(step_count=3).transition(
        RunStatus.CANCELLING,
        at=STARTED,
    )

    with pytest.raises(StopRequested) as exc_info:
        StopController(clock=FakeClock(STARTED)).check_before_model_call(cancelling)

    assert exc_info.value.reason == StopReason.CANCELLED


def test_first_model_call_is_allowed_before_any_token_usage_is_available() -> None:
    state = running_state(
        budget=make_budget(max_input_tokens=100, max_output_tokens=50),
        step_count=0,
    )

    StopController(clock=FakeClock(STARTED)).check_before_model_call(state)


@pytest.mark.parametrize(
    ("field", "budget_field", "budget_name"),
    [
        ("input_tokens", "max_input_tokens", "max_input_tokens"),
        ("output_tokens", "max_output_tokens", "max_output_tokens"),
    ],
)
def test_unknown_token_usage_blocks_later_model_calls_when_limit_is_configured(
    field: str,
    budget_field: str,
    budget_name: str,
) -> None:
    state = running_state(
        step_count=1,
        budget=make_budget(**{budget_field: 100}),
        token_usage=TokenUsage(),
    )

    with pytest.raises(StopRequested) as exc_info:
        StopController(clock=FakeClock(STARTED)).check_before_model_call(state)

    assert exc_info.value.reason == StopReason.TOKEN_USAGE_UNKNOWN
    assert exc_info.value.budget_name == budget_name
    assert exc_info.value.limit == 100
    assert exc_info.value.observed is None


@pytest.mark.parametrize(
    ("field", "budget_field", "budget_name"),
    [
        ("input_tokens", "max_input_tokens", "max_input_tokens"),
        ("output_tokens", "max_output_tokens", "max_output_tokens"),
    ],
)
def test_token_budget_blocks_when_known_usage_reaches_limit(
    field: str,
    budget_field: str,
    budget_name: str,
) -> None:
    state = running_state(
        step_count=1,
        budget=make_budget(**{budget_field: 100}),
        token_usage=TokenUsage(**{field: 100}),
    )

    with pytest.raises(StopRequested) as exc_info:
        StopController(clock=FakeClock(STARTED)).check_before_model_call(state)

    assert exc_info.value.reason == StopReason.BUDGET_EXHAUSTED
    assert exc_info.value.budget_name == budget_name
    assert exc_info.value.limit == 100
    assert exc_info.value.observed == 100


def test_token_budget_allows_known_usage_below_limit() -> None:
    state = running_state(
        step_count=1,
        budget=make_budget(max_input_tokens=100, max_output_tokens=50),
        token_usage=TokenUsage(input_tokens=99, output_tokens=49),
    )

    StopController(clock=FakeClock(STARTED)).check_before_model_call(state)


def test_unknown_token_usage_is_ignored_when_no_token_limit_is_configured() -> None:
    state = running_state(step_count=2)

    StopController(clock=FakeClock(STARTED)).check_before_model_call(state)


def test_only_configured_unknown_token_dimension_blocks_model_call() -> None:
    state = running_state(
        step_count=1,
        budget=make_budget(max_input_tokens=100),
        token_usage=TokenUsage(input_tokens=10, output_tokens=None),
    )

    StopController(clock=FakeClock(STARTED)).check_before_model_call(state)


def test_stop_checks_do_not_mutate_run_state() -> None:
    state = running_state(step_count=1, tool_call_count=2)
    before = state.model_dump(mode="python")

    controller = StopController(clock=FakeClock(STARTED))
    controller.check_before_model_call(state)
    controller.check_before_tool_call(state)

    assert state.model_dump(mode="python") == before
