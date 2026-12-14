"""运行时事件协议的单元测试。"""

from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
from pydantic import ValidationError

from forge.events import (
    AssistantDeltaData,
    ContextCompactedData,
    RunBudgetExceededData,
    RunCancelledData,
    RunCheckpointedData,
    RunCompletedData,
    RunFailedData,
    RunInputRequiredData,
    RunInterruptedData,
    RunStartedData,
    RunStatusChangedData,
    RuntimeEvent,
    RuntimeEventType,
    ToolApprovalOutcome,
    ToolApprovalRequiredData,
    ToolApprovalResolvedData,
    ToolCallCompletedData,
    ToolCallFailedData,
    ToolCallReconciledData,
    ToolCallReconciliationOutcome,
    ToolCallStartedData,
)

CREATED = datetime(2026, 12, 12, 8, 0, tzinfo=UTC)
RUN_ID = UUID("00000000-0000-0000-0000-000000000001")
SESSION_ID = UUID("00000000-0000-0000-0000-000000000002")
TOOL_CALL_ID = UUID("00000000-0000-0000-0000-000000000003")
MESSAGE_ID = UUID("00000000-0000-0000-0000-000000000004")
CHECKPOINT_ID = UUID("00000000-0000-0000-0000-000000000005")
APPROVAL_ID = UUID("00000000-0000-0000-0000-000000000006")
RESPONSE_ID = UUID("00000000-0000-0000-0000-000000000007")


def make_event(
    event_type: RuntimeEventType,
    data: object,
    **overrides: object,
) -> RuntimeEvent:
    """创建具有有效默认关联信息的事件。"""
    values: dict[str, object] = {
        "run_id": RUN_ID,
        "session_id": SESSION_ID,
        "sequence": 1,
        "type": event_type,
        "created_at": CREATED,
        "data": data,
    }
    if event_type in {
        RuntimeEventType.RUN_STARTED,
        RuntimeEventType.RUN_STATUS_CHANGED,
        RuntimeEventType.RUN_COMPLETED,
        RuntimeEventType.RUN_FAILED,
        RuntimeEventType.RUN_CANCELLED,
        RuntimeEventType.RUN_INTERRUPTED,
        RuntimeEventType.TOOL_APPROVAL_REQUIRED,
        RuntimeEventType.TOOL_APPROVAL_RESOLVED,
        RuntimeEventType.TOOL_CALL_RECONCILED,
    }:
        values["state_revision"] = 1
    values.update(overrides)
    return RuntimeEvent.model_validate(values)


def all_events() -> list[RuntimeEvent]:
    """返回每一种事件类型的有效样例。"""
    return [
        make_event(
            RuntimeEventType.RUN_STARTED,
            RunStartedData(started_at=CREATED),
        ),
        make_event(
            RuntimeEventType.RUN_STATUS_CHANGED,
            RunStatusChangedData(
                from_status="queued",
                to_status="running",
            ),
        ),
        make_event(
            RuntimeEventType.RUN_INPUT_REQUIRED,
            RunInputRequiredData(input_request_id=uuid4(), prompt="请确认目标分支。"),
        ),
        make_event(
            RuntimeEventType.RUN_INTERRUPTED,
            RunInterruptedData(reason="Worker 心跳超时"),
        ),
        make_event(
            RuntimeEventType.RUN_BUDGET_EXCEEDED,
            RunBudgetExceededData(
                budget_name="max_tool_calls",
                limit=10,
                observed=11,
            ),
        ),
        make_event(
            RuntimeEventType.RUN_CHECKPOINTED,
            RunCheckpointedData(checkpoint_seq=2, checkpoint_id=CHECKPOINT_ID),
        ),
        make_event(
            RuntimeEventType.RUN_COMPLETED,
            RunCompletedData(final_message_id=MESSAGE_ID),
        ),
        make_event(
            RuntimeEventType.RUN_FAILED,
            RunFailedData(error_code="provider_error", message="模型服务暂时不可用"),
        ),
        make_event(
            RuntimeEventType.RUN_CANCELLED,
            RunCancelledData(requested_by="user", reason="用户取消"),
        ),
        make_event(
            RuntimeEventType.ASSISTANT_DELTA,
            AssistantDeltaData(
                response_id=RESPONSE_ID,
                chunk_index=0,
                content="正在分析。",
            ),
        ),
        make_event(
            RuntimeEventType.TOOL_CALL_STARTED,
            ToolCallStartedData(tool_call_id=TOOL_CALL_ID, name="filesystem.read_file"),
        ),
        make_event(
            RuntimeEventType.TOOL_APPROVAL_REQUIRED,
            ToolApprovalRequiredData(
                tool_call_id=TOOL_CALL_ID,
                approval_id=APPROVAL_ID,
                name="shell.run",
            ),
        ),
        make_event(
            RuntimeEventType.TOOL_APPROVAL_RESOLVED,
            ToolApprovalResolvedData(
                approval_id=APPROVAL_ID,
                tool_call_id=TOOL_CALL_ID,
                outcome=ToolApprovalOutcome.APPROVED,
                reviewer_id="operator-1",
                policy_id=uuid4(),
                policy_version=1,
            ),
        ),
        make_event(
            RuntimeEventType.TOOL_CALL_COMPLETED,
            ToolCallCompletedData(
                tool_call_id=TOOL_CALL_ID,
                result_message_id=MESSAGE_ID,
                name="filesystem.read_file",
            ),
        ),
        make_event(
            RuntimeEventType.TOOL_CALL_FAILED,
            ToolCallFailedData(
                tool_call_id=TOOL_CALL_ID,
                name="shell.run",
                error_code="tool_timeout",
                message="命令执行超时",
            ),
        ),
        make_event(
            RuntimeEventType.TOOL_CALL_RECONCILED,
            ToolCallReconciledData(
                tool_call_id=TOOL_CALL_ID,
                name="filesystem.write_file",
                outcome=ToolCallReconciliationOutcome.CONFIRMED_NOT_EXECUTED,
                reviewer_id="operator-1",
                evidence_summary="执行日志确认请求没有到达文件系统",
            ),
            state_revision=1,
        ),
        make_event(
            RuntimeEventType.CONTEXT_COMPACTED,
            ContextCompactedData(
                checkpoint_seq=2,
                summary_message_id=MESSAGE_ID,
                tokens_before=12_000,
                tokens_after=3_000,
            ),
        ),
    ]


def test_runtime_event_requires_explicit_sequence_and_run_scope() -> None:
    with pytest.raises(ValidationError):
        RuntimeEvent(
            run_id=RUN_ID,
            session_id=SESSION_ID,
            type=RuntimeEventType.RUN_STARTED,
            data=RunStartedData(started_at=CREATED),
            state_revision=1,
        )

    event = make_event(
        RuntimeEventType.RUN_STARTED,
        RunStartedData(started_at=CREATED),
        sequence=42,
    )
    assert event.sequence == 42
    assert event.run_id == RUN_ID
    assert event.session_id == SESSION_ID


@pytest.mark.parametrize("sequence", [0, -1, True, 1.5])
def test_runtime_event_rejects_invalid_sequence(sequence: object) -> None:
    with pytest.raises(ValidationError):
        make_event(
            RuntimeEventType.RUN_STARTED,
            RunStartedData(started_at=CREATED),
            sequence=sequence,
        )


def test_runtime_event_rejects_unknown_event_type() -> None:
    with pytest.raises(ValidationError):
        RuntimeEvent(
            run_id=RUN_ID,
            session_id=SESSION_ID,
            sequence=1,
            type="run.unknown",
            data=RunStartedData(started_at=CREATED),
            state_revision=1,
        )


def test_runtime_event_rejects_mismatched_payload_type() -> None:
    with pytest.raises(ValidationError, match="必须使用"):
        make_event(
            RuntimeEventType.RUN_STARTED,
            RunFailedData(error_code="internal_error", message="失败"),
        )


def test_state_transition_events_require_state_revision() -> None:
    with pytest.raises(ValidationError, match="必须提供 state_revision"):
        RuntimeEvent(
            run_id=RUN_ID,
            session_id=SESSION_ID,
            sequence=1,
            type=RuntimeEventType.RUN_STATUS_CHANGED,
            data=RunStatusChangedData(
                from_status="queued",
                to_status="running",
            ),
        )


def test_non_state_events_may_omit_state_revision() -> None:
    event = make_event(
        RuntimeEventType.ASSISTANT_DELTA,
        AssistantDeltaData(
            response_id=RESPONSE_ID,
            chunk_index=0,
            content="hello",
        ),
    )
    assert event.state_revision is None


def test_all_event_types_round_trip_through_json() -> None:
    events = all_events()

    assert len(events) == len(RuntimeEventType)
    for event in events:
        restored = RuntimeEvent.model_validate_json(event.model_dump_json())
        assert restored == event
        assert restored.type == event.type
        assert restored.data == event.data


def test_runtime_event_uses_stable_uuid_and_versioned_json_fields() -> None:
    event = make_event(
        RuntimeEventType.TOOL_CALL_STARTED,
        ToolCallStartedData(tool_call_id=TOOL_CALL_ID, name="filesystem.read_file"),
        sequence=9,
    )
    data = event.model_dump(mode="json")

    assert data["schema_version"] == 1
    assert data["event_id"] == str(event.event_id)
    assert data["run_id"] == str(RUN_ID)
    assert data["session_id"] == str(SESSION_ID)
    assert data["sequence"] == 9
    assert data["type"] == "tool.call_started"
    assert data["data"]["tool_call_id"] == str(TOOL_CALL_ID)


def test_runtime_event_timestamps_are_normalized_to_utc() -> None:
    local_time = datetime.fromisoformat("2026-12-12T16:00:00+08:00")
    event = make_event(
        RuntimeEventType.RUN_STARTED,
        RunStartedData(started_at=local_time),
        created_at=local_time,
    )

    assert event.created_at == CREATED
    assert event.created_at.tzinfo == UTC
    assert event.data.started_at == CREATED


def test_runtime_event_rejects_naive_timestamps() -> None:
    with pytest.raises(ValidationError, match="必须包含时区信息"):
        make_event(
            RuntimeEventType.RUN_STARTED,
            RunStartedData(started_at=CREATED),
            created_at=datetime(2026, 12, 12, 8, 0),
        )

    with pytest.raises(ValidationError, match="必须包含时区信息"):
        RunStartedData(started_at=datetime(2026, 12, 12, 8, 0))


def test_runtime_event_and_payload_are_immutable() -> None:
    event = make_event(
        RuntimeEventType.TOOL_CALL_STARTED,
        ToolCallStartedData(tool_call_id=TOOL_CALL_ID, name="filesystem.read_file"),
    )

    with pytest.raises(ValidationError):
        event.sequence = 2  # type: ignore[misc]
    with pytest.raises(ValidationError):
        event.data.name = "shell.run"  # type: ignore[union-attr,misc]


def test_runtime_event_rejects_unknown_envelope_fields() -> None:
    with pytest.raises(ValidationError):
        RuntimeEvent(
            run_id=RUN_ID,
            session_id=SESSION_ID,
            sequence=1,
            type=RuntimeEventType.RUN_STARTED,
            data=RunStartedData(started_at=CREATED),
            state_revision=1,
            secret="must not be stored",
        )


def test_run_status_changed_requires_different_states() -> None:
    with pytest.raises(ValidationError, match="不能相同"):
        RunStatusChangedData(
            from_status="running",
            to_status="running",
        )


@pytest.mark.parametrize(
    ("event_model", "values"),
    [
        (
            RunStatusChangedData,
            {"from_status": "queued", "to_status": "running", "reason": " "},
        ),
        (RunInterruptedData, {"reason": " "}),
        (RunCancelledData, {"requested_by": "user", "reason": " "}),
    ],
)
def test_event_reason_fields_reject_blank_text(event_model, values) -> None:
    with pytest.raises(ValidationError, match="reason"):
        event_model(**values)


def test_assistant_delta_is_bounded_and_non_empty() -> None:
    with pytest.raises(ValidationError):
        AssistantDeltaData(response_id=RESPONSE_ID, chunk_index=0, content=" ")
    with pytest.raises(ValidationError):
        AssistantDeltaData(
            response_id=RESPONSE_ID,
            chunk_index=0,
            content="x" * 16_385,
        )
    with pytest.raises(ValidationError):
        AssistantDeltaData(response_id=RESPONSE_ID, chunk_index=True, content="x")


@pytest.mark.parametrize(
    ("event_model", "extra_fields"),
    [
        (ToolCallStartedData, {}),
        (ToolApprovalRequiredData, {"approval_id": APPROVAL_ID}),
        (ToolCallCompletedData, {"result_message_id": MESSAGE_ID}),
        (
            ToolCallFailedData,
            {"error_code": "tool_error", "message": "执行失败"},
        ),
    ],
)
@pytest.mark.parametrize("invalid_name", [" ", " shell.run", "shell.run "])
def test_tool_event_names_are_validated(event_model, extra_fields, invalid_name) -> None:
    with pytest.raises(ValidationError):
        event_model(
            tool_call_id=TOOL_CALL_ID,
            name=invalid_name,
            **extra_fields,
        )


def test_tool_completion_event_references_persisted_result_not_raw_output() -> None:
    event = make_event(
        RuntimeEventType.TOOL_CALL_COMPLETED,
        ToolCallCompletedData(
            tool_call_id=TOOL_CALL_ID,
            result_message_id=MESSAGE_ID,
            name="filesystem.read_file",
        ),
    )
    assert event.data.result_message_id == MESSAGE_ID
    with pytest.raises(ValidationError):
        ToolCallCompletedData(
            tool_call_id=TOOL_CALL_ID,
            result_message_id=MESSAGE_ID,
            name="filesystem.read_file",
            content="raw tool output",
        )


def test_tool_failure_event_requires_sanitized_machine_readable_error() -> None:
    with pytest.raises(ValidationError):
        ToolCallFailedData(
            tool_call_id=TOOL_CALL_ID,
            name="shell.run",
            error_code="Tool Timeout",
            message="超时",
        )
    with pytest.raises(ValidationError):
        ToolCallFailedData(
            tool_call_id=TOOL_CALL_ID,
            name="shell.run",
            error_code="tool_timeout",
            message="   ",
        )


def test_run_failure_event_requires_sanitized_machine_readable_error() -> None:
    with pytest.raises(ValidationError):
        RunFailedData(error_code="Internal Error", message="失败")
    with pytest.raises(ValidationError):
        RunFailedData(error_code="internal_error", message="  ")


def test_budget_exceeded_event_only_accepts_known_integer_budgets() -> None:
    event = RunBudgetExceededData(
        budget_name="max_tool_calls",
        limit=10,
        observed=11,
    )
    assert event.observed > event.limit

    with pytest.raises(ValidationError):
        RunBudgetExceededData(budget_name="unlimited", limit=10, observed=11)
    with pytest.raises(ValidationError):
        RunBudgetExceededData(budget_name="max_tool_calls", limit=10, observed=10)
    with pytest.raises(ValidationError):
        RunBudgetExceededData(budget_name="max_tool_calls", limit=True, observed=11)


def test_context_compaction_requires_non_increasing_token_count() -> None:
    with pytest.raises(ValidationError, match="不能大于"):
        ContextCompactedData(
            checkpoint_seq=1,
            summary_message_id=MESSAGE_ID,
            tokens_before=100,
            tokens_after=101,
        )


def test_context_compaction_accepts_zero_token_counts() -> None:
    event = ContextCompactedData(
        checkpoint_seq=1,
        summary_message_id=MESSAGE_ID,
        tokens_before=0,
        tokens_after=0,
    )
    assert event.tokens_after == 0


def test_checkpoint_sequence_must_be_positive() -> None:
    with pytest.raises(ValidationError):
        RunCheckpointedData(checkpoint_seq=0, checkpoint_id=CHECKPOINT_ID)


def test_run_input_required_prompt_is_bounded_and_non_empty() -> None:
    with pytest.raises(ValidationError):
        RunInputRequiredData(input_request_id=uuid4(), prompt=" ")
    with pytest.raises(ValidationError):
        RunInputRequiredData(input_request_id=uuid4(), prompt="x" * 4001)


def test_event_sequence_is_not_silently_generated() -> None:
    event = make_event(
        RuntimeEventType.RUN_CHECKPOINTED,
        RunCheckpointedData(checkpoint_seq=1, checkpoint_id=CHECKPOINT_ID),
    )
    assert event.sequence == 1
    assert event.sequence != 0
