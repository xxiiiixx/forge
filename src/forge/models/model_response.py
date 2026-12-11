"""定义模型适配器返回的统一完整响应协议。"""

from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from forge.models.messages import Message, MessageRole


class FinishReason(StrEnum):
    """模型本轮响应的结束原因。"""

    END_TURN = "end_turn"
    TOOL_CALLS = "tool_calls"
    MAX_TOKENS = "max_tokens"
    CONTENT_FILTER = "content_filter"
    UNKNOWN = "unknown"


class TokenUsage(BaseModel):
    """模型响应的 Token 使用统计。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    input_tokens: int | None = Field(
        default=None,
        ge=0,
        strict=True,
        description="输入 Token 数；未知时为空",
    )
    output_tokens: int | None = Field(
        default=None,
        ge=0,
        strict=True,
        description="输出 Token 数；未知时为空",
    )


class ModelResponse(BaseModel):
    """模型适配器返回给运行时的统一完整响应。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    message: Message = Field(description="模型生成的 assistant 消息")
    finish_reason: FinishReason = Field(description="模型本轮响应的结束原因")
    usage: TokenUsage | None = Field(
        default=None,
        description="模型提供的 Token 使用统计；未知时为空",
    )
    source_id: str | None = Field(
        default=None,
        min_length=1,
        max_length=256,
        description="模型供应商的原始响应标识，仅用于追踪",
    )
    is_refusal: bool = Field(
        default=False,
        strict=True,
        description="供应商是否明确将本次响应标记为拒绝",
    )

    @field_validator("source_id")
    @classmethod
    def validate_source_id(cls, value: str | None) -> str | None:
        """如果提供供应商响应标识，则必须包含非空白字符。"""
        if value is not None and not value.strip():
            raise ValueError("source_id 不能是空白字符串")
        return value

    @model_validator(mode="after")
    def validate_response(self) -> "ModelResponse":
        """校验消息角色、工具调用和结束原因之间的一致性。"""
        if self.message.role != MessageRole.ASSISTANT:
            raise ValueError("ModelResponse.message.role 必须是 assistant")

        has_tool_calls = bool(self.message.tool_calls)
        if has_tool_calls and self.finish_reason != FinishReason.TOOL_CALLS:
            raise ValueError("包含 tool_calls 时 finish_reason 必须是 tool_calls")
        if self.finish_reason == FinishReason.TOOL_CALLS and not has_tool_calls:
            raise ValueError("finish_reason 为 tool_calls 时必须至少包含一个 ToolCall")
        if self.is_refusal and has_tool_calls:
            raise ValueError("拒绝响应不能同时包含 tool_calls")

        return self
