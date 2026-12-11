"""定义工具执行结果及结构化错误协议。"""

from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class ToolError(BaseModel):
    """可安全返回给模型和用户的工具错误信息。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    code: str = Field(
        min_length=1,
        max_length=64,
        pattern=r"^[a-z][a-z0-9_]*$",
        description="稳定的机器可读错误代码",
    )
    message: str = Field(
        min_length=1,
        max_length=4000,
        description="经过脱敏处理、可供模型理解的错误描述",
    )

    @field_validator("message")
    @classmethod
    def validate_message(cls, value: str) -> str:
        """错误描述不能只有空白字符。"""
        if not value.strip():
            raise ValueError("错误描述不能为空")
        return value


class ToolResult(BaseModel):
    """描述一次工具调用的最终结果，不包含执行过程状态。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    tool_call_id: UUID = Field(description="对应 ToolCall 的 Forge 内部唯一标识")
    name: str = Field(
        min_length=1,
        max_length=256,
        description="实际执行的工具名称，必须与对应 ToolCall 的名称一致",
    )
    content: str | None = Field(
        default=None,
        description="成功时的文本结果；允许空字符串",
    )
    error: ToolError | None = Field(
        default=None,
        description="失败时的结构化错误；与 content 互斥",
    )

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str) -> str:
        """工具名称不能为空，也不能带首尾空白。"""
        if not value.strip():
            raise ValueError("工具名称不能为空")
        if value != value.strip():
            raise ValueError("工具名称不能包含首尾空白")
        return value

    @model_validator(mode="after")
    def validate_outcome(self) -> "ToolResult":
        """结果必须且只能表达成功或失败中的一种。"""
        has_content = self.content is not None
        has_error = self.error is not None
        if has_content == has_error:
            raise ValueError("ToolResult 必须且只能包含 content 或 error 其中之一")
        return self
