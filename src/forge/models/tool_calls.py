"""定义模型供应商无关的工具调用协议。"""

from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, JsonValue, field_validator


class ToolCall(BaseModel):
    """描述模型请求运行时执行的一次工具调用。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: UUID = Field(default_factory=uuid4, description="Forge 内部生成的工具调用唯一标识")
    name: str = Field(min_length=1, max_length=256, description="工具注册名称")
    arguments: dict[str, JsonValue] = Field(description="经过解析的 JSON 对象参数")
    source_id: str | None = Field(
        default=None,
        min_length=1,
        max_length=256,
        description="模型供应商返回的原始工具调用标识，仅用于追踪和关联",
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

    @field_validator("source_id")
    @classmethod
    def validate_source_id(cls, value: str | None) -> str | None:
        """如果提供供应商调用标识，则必须包含非空白字符。"""
        if value is not None and not value.strip():
            raise ValueError("source_id 不能是空白字符串")
        return value
