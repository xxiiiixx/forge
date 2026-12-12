"""定义可持久化、可重放的运行时事件协议。"""

from datetime import UTC, datetime
from enum import StrEnum
from typing import Literal
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from forge.models.run_state import RunStatus


class RuntimeEventType(StrEnum):
    """运行时事件名称。"""

    RUN_STARTED = "run.started"
    RUN_STATUS_CHANGED = "run.status_changed"
    RUN_INPUT_REQUIRED = "run.input_required"
    RUN_INTERRUPTED = "run.interrupted"
    RUN_BUDGET_EXCEEDED = "run.budget_exceeded"
    RUN_CHECKPOINTED = "run.checkpointed"
    RUN_COMPLETED = "run.completed"
    RUN_FAILED = "run.failed"
    RUN_CANCELLED = "run.cancelled"
    ASSISTANT_DELTA = "assistant.delta"
    TOOL_CALL_STARTED = "tool.call_started"
    TOOL_APPROVAL_REQUIRED = "tool.approval_required"
    TOOL_CALL_COMPLETED = "tool.call_completed"
    TOOL_CALL_FAILED = "tool.call_failed"
    CONTEXT_COMPACTED = "context.compacted"


class _EventData(BaseModel):
    """事件专属数据的不可变基类。"""

    model_config = ConfigDict(extra="forbid", frozen=True)


def _normalize_timestamp(value: datetime, field_name: str) -> datetime:
    """拒绝无时区时间，并统一转换为 UTC。"""
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{field_name} 必须包含时区信息")
    return value.astimezone(UTC)


def _validate_name(value: str) -> str:
    """校验工具名称非空且不带首尾空白。"""
    if not value.strip():
        raise ValueError("工具名称不能为空")
    if value != value.strip():
        raise ValueError("工具名称不能包含首尾空白")
    return value


def _validate_message(value: str, field_name: str) -> str:
    """校验面向用户或模型的脱敏消息。"""
    if not value.strip():
        raise ValueError(f"{field_name} 不能为空")
    return value


class RunStartedData(_EventData):
    """运行任务开始事件的数据。"""

    started_at: datetime = Field(description="运行首次开始执行的时间")

    @field_validator("started_at")
    @classmethod
    def normalize_started_at(cls, value: datetime) -> datetime:
        return _normalize_timestamp(value, "started_at")


class RunStatusChangedData(_EventData):
    """运行任务状态变化事件的数据。"""

    from_status: RunStatus = Field(description="迁移前状态")
    to_status: RunStatus = Field(description="迁移后状态")
    reason: str | None = Field(default=None, max_length=512, description="可选的迁移原因")

    @model_validator(mode="after")
    def validate_status_change(self) -> "RunStatusChangedData":
        if self.from_status == self.to_status:
            raise ValueError("状态变化事件的 from_status 和 to_status 不能相同")
        if self.reason is not None and not self.reason.strip():
            raise ValueError("reason 不能是空白字符串")
        return self


class RunInputRequiredData(_EventData):
    """运行任务等待用户补充信息事件的数据。"""

    input_request_id: UUID = Field(description="用户输入请求的唯一标识")
    prompt: str = Field(min_length=1, max_length=4000, description="向用户展示的补充信息请求")

    @field_validator("prompt")
    @classmethod
    def validate_prompt(cls, value: str) -> str:
        return _validate_message(value, "prompt")


class RunInterruptedData(_EventData):
    """运行任务进程异常中断事件的数据。"""

    reason: str = Field(min_length=1, max_length=4000, description="脱敏后的中断原因")

    @field_validator("reason")
    @classmethod
    def validate_reason(cls, value: str) -> str:
        return _validate_message(value, "reason")


class RunBudgetExceededData(_EventData):
    """运行任务触发整数型资源预算上限事件的数据。"""

    budget_name: Literal[
        "max_model_steps",
        "max_runtime_seconds",
        "max_tool_calls",
        "max_concurrent_tools",
        "max_tool_output_bytes",
        "max_input_tokens",
        "max_output_tokens",
    ] = Field(description="触发的预算字段")
    limit: int = Field(gt=0, strict=True, description="配置的资源上限")
    observed: int = Field(gt=0, strict=True, description="实际观测到的资源消耗")

    @model_validator(mode="after")
    def validate_budget_exceeded(self) -> "RunBudgetExceededData":
        if self.observed <= self.limit:
            raise ValueError("observed 必须大于 limit 才能表示预算超限")
        return self


class RunCheckpointedData(_EventData):
    """运行任务检查点成功持久化事件的数据。"""

    checkpoint_seq: int = Field(gt=0, strict=True, description="单次运行内单调递增的检查点序号")
    checkpoint_id: UUID = Field(description="已持久化检查点的唯一标识")


class RunCompletedData(_EventData):
    """运行任务成功完成事件的数据。"""

    final_message_id: UUID = Field(description="最终 assistant 消息的唯一标识")


class RunFailedData(_EventData):
    """运行任务失败事件的数据。"""

    error_code: str = Field(
        min_length=1,
        max_length=64,
        pattern=r"^[a-z][a-z0-9_]*$",
        description="稳定的机器可读失败代码",
    )
    message: str = Field(min_length=1, max_length=4000, description="经过脱敏处理的失败描述")

    @field_validator("message")
    @classmethod
    def validate_failure_message(cls, value: str) -> str:
        return _validate_message(value, "message")


class RunCancelledData(_EventData):
    """运行任务取消完成事件的数据。"""

    requested_by: Literal["user", "system"] = Field(description="取消请求来源")
    reason: str | None = Field(default=None, max_length=512, description="可选的取消原因")

    @field_validator("reason")
    @classmethod
    def validate_cancel_reason(cls, value: str | None) -> str | None:
        if value is not None and not value.strip():
            raise ValueError("reason 不能是空白字符串")
        return value


class AssistantDeltaData(_EventData):
    """模型流式文本片段事件的数据。"""

    response_id: UUID = Field(description="Forge 为本次模型响应生成的关联标识")
    chunk_index: int = Field(ge=0, strict=True, description="本次响应内从 0 开始的片段序号")
    content: str = Field(min_length=1, max_length=16_384, description="文本片段")

    @field_validator("content")
    @classmethod
    def validate_content(cls, value: str) -> str:
        return _validate_message(value, "content")


class ToolCallStartedData(_EventData):
    """工具开始执行事件的数据。"""

    tool_call_id: UUID = Field(description="Forge 内部工具调用标识")
    name: str = Field(min_length=1, max_length=256, description="工具注册名称")

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str) -> str:
        return _validate_name(value)


class ToolApprovalRequiredData(_EventData):
    """工具调用等待用户审批事件的数据。"""

    tool_call_id: UUID = Field(description="Forge 内部工具调用标识")
    approval_id: UUID = Field(description="审批请求的唯一标识")
    name: str = Field(min_length=1, max_length=256, description="工具注册名称")

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str) -> str:
        return _validate_name(value)


class ToolCallCompletedData(_EventData):
    """工具执行成功事件的数据。"""

    tool_call_id: UUID = Field(description="Forge 内部工具调用标识")
    result_message_id: UUID = Field(description="已持久化工具结果消息的唯一标识")
    name: str = Field(min_length=1, max_length=256, description="工具注册名称")

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str) -> str:
        return _validate_name(value)


class ToolCallFailedData(_EventData):
    """工具执行失败事件的数据。"""

    tool_call_id: UUID = Field(description="Forge 内部工具调用标识")
    name: str = Field(min_length=1, max_length=256, description="工具注册名称")
    error_code: str = Field(
        min_length=1,
        max_length=64,
        pattern=r"^[a-z][a-z0-9_]*$",
        description="稳定的机器可读错误代码",
    )
    message: str = Field(min_length=1, max_length=4000, description="经过脱敏处理的错误描述")

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str) -> str:
        return _validate_name(value)

    @field_validator("message")
    @classmethod
    def validate_failure_message(cls, value: str) -> str:
        return _validate_message(value, "message")


class ContextCompactedData(_EventData):
    """上下文压缩完成事件的数据。"""

    checkpoint_seq: int = Field(gt=0, strict=True, description="关联检查点序号")
    summary_message_id: UUID = Field(description="已持久化摘要消息的唯一标识")
    tokens_before: int = Field(ge=0, strict=True, description="压缩前估算 Token 数")
    tokens_after: int = Field(ge=0, strict=True, description="压缩后估算 Token 数")

    @model_validator(mode="after")
    def validate_token_reduction(self) -> "ContextCompactedData":
        if self.tokens_after > self.tokens_before:
            raise ValueError("压缩后的 Token 数不能大于压缩前")
        return self


RuntimeEventData = (
    RunStartedData
    | RunStatusChangedData
    | RunInputRequiredData
    | RunInterruptedData
    | RunBudgetExceededData
    | RunCheckpointedData
    | RunCompletedData
    | RunFailedData
    | RunCancelledData
    | AssistantDeltaData
    | ToolCallStartedData
    | ToolApprovalRequiredData
    | ToolCallCompletedData
    | ToolCallFailedData
    | ContextCompactedData
)

_EVENT_DATA_TYPES: dict[RuntimeEventType, type[_EventData]] = {
    RuntimeEventType.RUN_STARTED: RunStartedData,
    RuntimeEventType.RUN_STATUS_CHANGED: RunStatusChangedData,
    RuntimeEventType.RUN_INPUT_REQUIRED: RunInputRequiredData,
    RuntimeEventType.RUN_INTERRUPTED: RunInterruptedData,
    RuntimeEventType.RUN_BUDGET_EXCEEDED: RunBudgetExceededData,
    RuntimeEventType.RUN_CHECKPOINTED: RunCheckpointedData,
    RuntimeEventType.RUN_COMPLETED: RunCompletedData,
    RuntimeEventType.RUN_FAILED: RunFailedData,
    RuntimeEventType.RUN_CANCELLED: RunCancelledData,
    RuntimeEventType.ASSISTANT_DELTA: AssistantDeltaData,
    RuntimeEventType.TOOL_CALL_STARTED: ToolCallStartedData,
    RuntimeEventType.TOOL_APPROVAL_REQUIRED: ToolApprovalRequiredData,
    RuntimeEventType.TOOL_CALL_COMPLETED: ToolCallCompletedData,
    RuntimeEventType.TOOL_CALL_FAILED: ToolCallFailedData,
    RuntimeEventType.CONTEXT_COMPACTED: ContextCompactedData,
}


class RuntimeEvent(BaseModel):
    """不可变的单次运行事件信封。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal[1] = Field(default=1, description="事件协议版本")
    event_id: UUID = Field(default_factory=uuid4, description="全局唯一事件标识")
    run_id: UUID = Field(description="所属运行任务标识")
    session_id: UUID = Field(description="所属会话标识")
    sequence: int = Field(
        gt=0,
        strict=True,
        description="在所属 run_id 内单调递增的事件序号，由 EventStore 在事务中分配",
    )
    type: RuntimeEventType = Field(description="RuntimeEventType 事件名称")
    created_at: datetime = Field(
        default_factory=lambda: datetime.now(UTC),
        description="事件发生时间，统一转换为 UTC",
    )
    state_revision: int | None = Field(
        default=None,
        ge=0,
        strict=True,
        description="若事件对应 RunState 更新，则记录该事务提交后的 revision",
    )
    data: RuntimeEventData = Field(description="与事件类型严格对应的类型化数据")

    @field_validator("created_at")
    @classmethod
    def normalize_created_at(cls, value: datetime) -> datetime:
        return _normalize_timestamp(value, "created_at")

    @model_validator(mode="after")
    def validate_event_data(self) -> "RuntimeEvent":
        """确保事件名称、数据类型和状态版本之间保持一致。"""
        expected_data_type = _EVENT_DATA_TYPES[self.type]
        if not isinstance(self.data, expected_data_type):
            raise ValueError(
                f"type={self.type.value} 必须使用 {expected_data_type.__name__}，"
                f"实际收到 {type(self.data).__name__}"
            )

        state_events = {
            RuntimeEventType.RUN_STARTED,
            RuntimeEventType.RUN_STATUS_CHANGED,
            RuntimeEventType.RUN_COMPLETED,
            RuntimeEventType.RUN_FAILED,
            RuntimeEventType.RUN_CANCELLED,
            RuntimeEventType.RUN_INTERRUPTED,
        }
        if self.type in state_events:
            if self.state_revision is None:
                raise ValueError(f"type={self.type.value} 必须提供 state_revision")
            if self.state_revision == 0:
                raise ValueError("状态变化事件的 state_revision 必须大于 0")

        return self
