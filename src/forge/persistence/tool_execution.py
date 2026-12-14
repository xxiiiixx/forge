"""工具调用的持久化执行记录与恢复状态。"""

from datetime import UTC, datetime
from enum import StrEnum
from uuid import UUID

from pydantic import Field, field_validator, model_validator

from forge.base import ImmutableModel
from forge.models import ToolCall, ToolResult
from forge.validation import normalize_utc_timestamp


class ToolExecutionStatus(StrEnum):
    """单次工具调用的持久化执行状态。"""

    PREPARED = "prepared"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    UNKNOWN = "unknown"


class StoredToolExecution(ImmutableModel):
    """可在进程重启后核对的工具执行记录。"""

    run_id: UUID = Field(description="所属运行任务")
    tool_call: ToolCall = Field(description="不可变的原始工具调用")
    status: ToolExecutionStatus = Field(description="持久化执行状态")
    result: ToolResult | None = Field(default=None, description="已知的最终工具结果")
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))

    @field_validator("created_at", "updated_at")
    @classmethod
    def normalize_timestamps(cls, value: datetime, info: object) -> datetime:
        return normalize_utc_timestamp(value, getattr(info, "field_name", "timestamp"))

    @model_validator(mode="after")
    def validate_outcome(self) -> "StoredToolExecution":
        if self.updated_at < self.created_at:
            raise ValueError("updated_at 不能早于 created_at")
        if self.status in {ToolExecutionStatus.COMPLETED, ToolExecutionStatus.FAILED}:
            if self.result is None:
                raise ValueError("completed/failed 执行记录必须包含 result")
            if self.result.tool_call_id != self.tool_call.id:
                raise ValueError("工具结果必须关联原始 ToolCall ID")
            if self.result.name != self.tool_call.name:
                raise ValueError("工具结果名称必须与原始 ToolCall 一致")
            if (self.status == ToolExecutionStatus.FAILED) != (self.result.error is not None):
                raise ValueError("执行状态必须与工具结果成功/失败类型一致")
        elif self.result is not None:
            raise ValueError("非终态工具执行记录不能包含 result")
        return self
