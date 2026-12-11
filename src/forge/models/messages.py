"""定义与模型供应商无关的统一消息协议。"""

from datetime import datetime, timezone
from enum import StrEnum
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from forge.models.tool_calls import ToolCall


class MessageRole(StrEnum):
    """消息发送方角色。"""

    SYSTEM = "system"
    USER = "user"
    ASSISTANT = "assistant"
    TOOL = "tool"


class Message(BaseModel):
    """Forge 内部使用的标准消息。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: UUID = Field(default_factory=uuid4, description="消息唯一标识")
    role: MessageRole = Field(description="消息发送方角色")
    content: str | None = Field(
        default=None,
        description="消息文本；仅包含结构化工具调用的 assistant 消息可以为空",
    )
    tool_calls: tuple[ToolCall, ...] = Field(
        default_factory=tuple,
        description="assistant 消息发起的工具调用列表",
    )
    name: str | None = Field(
        default=None,
        description="工具消息对应的工具名称，仅 role=tool 时使用",
    )
    tool_call_id: UUID | None = Field(
        default=None,
        description="工具消息对应的 Forge 内部工具调用标识，仅 role=tool 时使用",
    )
    is_error: bool = Field(
        default=False,
        description="工具消息是否表示执行失败，仅 role=tool 时使用",
    )
    created_at: datetime = Field(
        default_factory=lambda: datetime.now(timezone.utc),
        description="带时区的消息创建时间，统一转换为 UTC",
    )

    @field_validator("created_at")
    @classmethod
    def normalize_created_at(cls, value: datetime) -> datetime:
        """拒绝无时区时间，并将有效时间统一转换为 UTC。"""
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("created_at 必须包含时区信息")
        return value.astimezone(timezone.utc)

    @model_validator(mode="after")
    def validate_role_fields(self) -> "Message":
        """确保工具调用和工具关联字段只出现在对应角色的消息中。"""
        if self.role in {MessageRole.SYSTEM, MessageRole.USER} and self.content is None:
            raise ValueError(f"role={self.role.value} 时 content 不能为空")

        if self.role == MessageRole.TOOL:
            if self.content is None:
                raise ValueError("role=tool 时必须提供 content")
            if not self.name or not self.name.strip():
                raise ValueError("role=tool 时必须提供非空 name")
            if self.tool_call_id is None:
                raise ValueError("role=tool 时必须提供 tool_call_id")
            if self.tool_calls:
                raise ValueError("role=tool 不能包含 tool_calls")
        else:
            if self.name is not None or self.tool_call_id is not None:
                raise ValueError("name 和 tool_call_id 只能用于 role=tool 的消息")
            if self.is_error:
                raise ValueError("is_error 只能用于 role=tool 的消息")

        if self.role != MessageRole.ASSISTANT and self.tool_calls:
            raise ValueError("tool_calls 只能用于 role=assistant 的消息")

        return self
