"""定义可持久化、可重放的运行时事件协议。"""

from datetime import UTC, datetime
from enum import StrEnum
from typing import Literal
from uuid import UUID, uuid4

from pydantic import Field, ValidationInfo, field_validator, model_validator

from forge.base import ImmutableModel
from forge.models.run_state import RunStatus
from forge.validation import (
    MACHINE_CODE_MAX_LENGTH,
    MACHINE_CODE_PATTERN,
    normalize_utc_timestamp,
    validate_non_blank,
    validate_optional_non_blank,
    validate_trimmed_name,
)


class RuntimeEventType(StrEnum):
    """运行时事件名称。"""

    RUN_STARTED = "run.started"  # 运行开始。
    RUN_STATUS_CHANGED = "run.status_changed"  # 运行生命周期状态变化。
    RUN_INPUT_REQUIRED = "run.input_required"  # 运行等待用户补充信息。
    RUN_INTERRUPTED = "run.interrupted"  # 运行进程异常中断。
    RUN_BUDGET_EXCEEDED = "run.budget_exceeded"  # 运行触发资源预算上限。
    RUN_CHECKPOINTED = "run.checkpointed"  # 检查点已持久化。
    RUN_COMPLETED = "run.completed"  # 运行成功结束。
    RUN_FAILED = "run.failed"  # 运行失败结束。
    RUN_CANCELLED = "run.cancelled"  # 运行取消完成。
    ASSISTANT_DELTA = "assistant.delta"  # Assistant 流式文本片段。
    TOOL_CALL_STARTED = "tool.call_started"  # 工具开始执行。
    TOOL_APPROVAL_REQUIRED = "tool.approval_required"  # 工具调用需要用户审批。
    TOOL_APPROVAL_RESOLVED = "tool.approval_resolved"  # 用户已批准或拒绝工具调用。
    TOOL_CALL_COMPLETED = "tool.call_completed"  # 工具执行成功。
    TOOL_CALL_FAILED = "tool.call_failed"  # 工具执行失败。
    TOOL_CALL_RECONCILED = "tool.call_reconciled"  # 人工核对工具调用的未知结果。
    CONTEXT_COMPACTED = "context.compacted"  # 上下文压缩完成。


class ToolApprovalOutcome(StrEnum):
    """用户对单次工具审批请求作出的决策。"""

    APPROVED = "approved"
    REJECTED = "rejected"


class ToolCallReconciliationOutcome(StrEnum):
    """人工核对后确认的工具调用实际结果。"""

    CONFIRMED_NOT_EXECUTED = "confirmed_not_executed"
    CONFIRMED_SUCCEEDED = "confirmed_succeeded"
    CONFIRMED_FAILED = "confirmed_failed"


class _EventData(ImmutableModel):
    """事件专属数据的不可变基类。"""

    @field_validator("name", check_fields=False)
    @classmethod
    def validate_tool_name(cls, value: str) -> str:
        """统一校验工具注册名称。"""
        return validate_trimmed_name(value)

    @field_validator("prompt", "message", "content", check_fields=False)
    @classmethod
    def validate_non_blank_text(cls, value: str, info: ValidationInfo) -> str:
        """统一校验必填文本字段，同时保留字段级错误信息。"""
        return validate_non_blank(value, info.field_name)

    @field_validator("reason", check_fields=False)
    @classmethod
    def validate_reason(cls, value: str | None, info: ValidationInfo) -> str | None:
        """根据原因字段是否必填，统一校验非空白内容。"""
        if value is None:
            return None
        if cls.model_fields[info.field_name].is_required():
            return validate_non_blank(value, info.field_name)
        return validate_optional_non_blank(value, info.field_name)


class RunStartedData(_EventData):
    """运行任务开始事件的数据。"""

    started_at: datetime = Field(description="运行首次开始执行的时间")

    @field_validator("started_at")
    @classmethod
    def normalize_started_at(cls, value: datetime) -> datetime:
        return normalize_utc_timestamp(value, "started_at")


class RunStatusChangedData(_EventData):
    """运行任务状态变化事件的数据。"""

    from_status: RunStatus = Field(description="迁移前状态")
    to_status: RunStatus = Field(description="迁移后状态")
    reason: str | None = Field(default=None, max_length=512, description="可选的迁移原因")

    @model_validator(mode="after")
    def validate_status_change(self) -> "RunStatusChangedData":
        if self.from_status == self.to_status:
            raise ValueError("状态变化事件的 from_status 和 to_status 不能相同")
        return self


class RunInputRequiredData(_EventData):
    """运行任务等待用户补充信息事件的数据。"""

    input_request_id: UUID = Field(description="用户输入请求的唯一标识")
    prompt: str = Field(min_length=1, max_length=4000, description="向用户展示的补充信息请求")


class RunInterruptedData(_EventData):
    """运行任务进程异常中断事件的数据。"""

    reason: str = Field(min_length=1, max_length=4000, description="脱敏后的中断原因")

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
        max_length=MACHINE_CODE_MAX_LENGTH,
        pattern=MACHINE_CODE_PATTERN,
        description="稳定的机器可读失败代码",
    )
    message: str = Field(min_length=1, max_length=4000, description="经过脱敏处理的失败描述")


class RunCancelledData(_EventData):
    """运行任务取消完成事件的数据。"""

    requested_by: Literal["user", "system"] = Field(description="取消请求来源")
    reason: str | None = Field(default=None, max_length=512, description="可选的取消原因")

class AssistantDeltaData(_EventData):
    """模型流式文本片段事件的数据。"""

    response_id: UUID = Field(description="Forge 为本次模型响应生成的关联标识")
    chunk_index: int = Field(ge=0, strict=True, description="本次响应内从 0 开始的片段序号")
    content: str = Field(min_length=1, max_length=16_384, description="文本片段")


class ToolCallStartedData(_EventData):
    """工具开始执行事件的数据。"""

    tool_call_id: UUID = Field(description="Forge 内部工具调用标识")
    name: str = Field(min_length=1, max_length=256, description="工具注册名称")


class ToolApprovalRequiredData(_EventData):
    """工具调用等待用户审批事件的数据。"""

    tool_call_id: UUID = Field(description="Forge 内部工具调用标识")
    approval_id: UUID = Field(description="审批请求的唯一标识")
    name: str = Field(min_length=1, max_length=256, description="工具注册名称")


class ToolApprovalResolvedData(_EventData):
    """用户批准或拒绝工具调用的事件数据。"""

    approval_id: UUID = Field(description="审批请求的唯一标识")
    tool_call_id: UUID = Field(description="Forge 内部工具调用标识")
    outcome: ToolApprovalOutcome = Field(description="用户作出的审批决策")
    reviewer_id: str = Field(
        min_length=1,
        max_length=128,
        description="作出决策的已认证操作者标识",
    )
    policy_id: UUID = Field(description="创建审批请求时的策略快照 ID")
    policy_version: int = Field(gt=0, strict=True, description="创建审批请求时的策略版本")

    @field_validator("reviewer_id")
    @classmethod
    def validate_reviewer_id(cls, value: str) -> str:
        """审批人标识必须是规范化的非空文本。"""
        return validate_trimmed_name(value, "reviewer_id")


class ToolCallCompletedData(_EventData):
    """工具执行成功事件的数据。"""

    tool_call_id: UUID = Field(description="Forge 内部工具调用标识")
    result_message_id: UUID = Field(description="已持久化工具结果消息的唯一标识")
    name: str = Field(min_length=1, max_length=256, description="工具注册名称")


class ToolCallFailedData(_EventData):
    """工具执行失败事件的数据。"""

    tool_call_id: UUID = Field(description="Forge 内部工具调用标识")
    name: str = Field(min_length=1, max_length=256, description="工具注册名称")
    error_code: str = Field(
        min_length=1,
        max_length=MACHINE_CODE_MAX_LENGTH,
        pattern=MACHINE_CODE_PATTERN,
        description="稳定的机器可读错误代码",
    )
    message: str = Field(min_length=1, max_length=4000, description="经过脱敏处理的错误描述")


class ToolCallReconciledData(_EventData):
    """工具执行结果人工核对事件的数据。"""

    tool_call_id: UUID = Field(description="已完成核对的 Forge 工具调用标识")
    name: str = Field(min_length=1, max_length=256, description="工具注册名称")
    outcome: ToolCallReconciliationOutcome = Field(description="人工确认的实际执行结果")
    reviewer_id: str = Field(
        min_length=1,
        max_length=128,
        description="执行人工核对的已认证操作者标识",
    )
    evidence_summary: str = Field(
        min_length=1,
        max_length=2000,
        description="核对依据摘要，不应包含凭据或不必要的敏感数据",
    )
    result_message_id: UUID | None = Field(
        default=None,
        description="确认成功或失败时与结果一起持久化的 tool 消息标识",
    )

    @field_validator("reviewer_id")
    @classmethod
    def validate_reviewer_id(cls, value: str) -> str:
        return validate_trimmed_name(value, "reviewer_id")

    @field_validator("evidence_summary")
    @classmethod
    def validate_evidence_summary(cls, value: str) -> str:
        return validate_non_blank(value, "evidence_summary")

    @model_validator(mode="after")
    def validate_reconciliation_result(self) -> "ToolCallReconciledData":
        requires_result = self.outcome != ToolCallReconciliationOutcome.CONFIRMED_NOT_EXECUTED
        if requires_result != (self.result_message_id is not None):
            raise ValueError("只有确认工具成功或失败时才能提供 result_message_id")
        return self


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


# 事件数据联合类型：限制 RuntimeEvent.data 只能使用已登记的事件载荷模型。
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
    | ToolApprovalResolvedData
    | ToolCallCompletedData
    | ToolCallFailedData
    | ToolCallReconciledData
    | ContextCompactedData
)

# 将事件名称映射到唯一载荷类型，避免事件类型与 data 结构错配。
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
    RuntimeEventType.TOOL_APPROVAL_RESOLVED: ToolApprovalResolvedData,
    RuntimeEventType.TOOL_CALL_COMPLETED: ToolCallCompletedData,
    RuntimeEventType.TOOL_CALL_FAILED: ToolCallFailedData,
    RuntimeEventType.TOOL_CALL_RECONCILED: ToolCallReconciledData,
    RuntimeEventType.CONTEXT_COMPACTED: ContextCompactedData,
}

# 这些事件描述已提交的运行状态变化，因此必须携带对应的 state_revision。
_STATE_EVENT_TYPES = frozenset(
    {
        RuntimeEventType.RUN_STARTED,
        RuntimeEventType.RUN_STATUS_CHANGED,
        RuntimeEventType.RUN_COMPLETED,
        RuntimeEventType.RUN_FAILED,
        RuntimeEventType.RUN_CANCELLED,
        RuntimeEventType.RUN_INTERRUPTED,
        RuntimeEventType.TOOL_APPROVAL_REQUIRED,
        RuntimeEventType.TOOL_APPROVAL_RESOLVED,
        RuntimeEventType.TOOL_CALL_RECONCILED,
    }
)


class RuntimeEvent(ImmutableModel):
    """不可变的单次运行事件信封。"""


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
        return normalize_utc_timestamp(value, "created_at")

    @model_validator(mode="after")
    def validate_event_data(self) -> "RuntimeEvent":
        """确保事件名称、数据类型和状态版本之间保持一致。"""
        expected_data_type = _EVENT_DATA_TYPES[self.type]
        if not isinstance(self.data, expected_data_type):
            raise ValueError(
                f"type={self.type.value} 必须使用 {expected_data_type.__name__}，"
                f"实际收到 {type(self.data).__name__}"
            )

        if self.type in _STATE_EVENT_TYPES:
            if self.state_revision is None:
                raise ValueError(f"type={self.type.value} 必须提供 state_revision")
            if self.state_revision == 0:
                raise ValueError("状态变化事件的 state_revision 必须大于 0")

        return self
