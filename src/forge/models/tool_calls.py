"""定义模型供应商无关的工具调用协议。"""

from collections.abc import Mapping
from math import isfinite
from types import MappingProxyType
from typing import Any
from uuid import UUID, uuid4

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    field_serializer,
    field_validator,
)


def _freeze_json(value: Any) -> Any:
    """递归冻结 JSON 对象，防止模型创建后通过嵌套容器修改参数。"""
    if isinstance(value, Mapping):
        return MappingProxyType({key: _freeze_json(item) for key, item in value.items()})
    if isinstance(value, list):
        return tuple(_freeze_json(item) for item in value)
    if isinstance(value, float) and not isfinite(value):
        raise ValueError("工具参数中的浮点数必须是有限值")
    return value


def _thaw_json(value: Any) -> Any:
    """将内部不可变 JSON 容器转换为可序列化的标准字典和列表。"""
    if isinstance(value, Mapping):
        return {key: _thaw_json(item) for key, item in value.items()}
    if isinstance(value, (tuple, list)):
        return [_thaw_json(item) for item in value]
    return value


class ToolCall(BaseModel):
    """描述模型请求运行时执行的一次工具调用。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: UUID = Field(default_factory=uuid4, description="Forge 内部生成的工具调用唯一标识")
    name: str = Field(min_length=1, max_length=256, description="工具注册名称")
    arguments: Mapping[str, JsonValue] = Field(description="经过解析且递归冻结的 JSON 对象参数")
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

    @field_validator("arguments", mode="after")
    @classmethod
    def freeze_arguments(cls, value: Mapping[str, JsonValue]) -> Mapping[str, JsonValue]:
        """递归冻结参数，并拒绝 JSON 不支持的非有限浮点数。"""
        return _freeze_json(value)

    @field_serializer("arguments", return_type=dict[str, JsonValue])
    def serialize_arguments(self, value: Mapping[str, JsonValue]) -> dict[str, JsonValue]:
        """序列化时恢复标准 JSON 对象，不暴露内部不可变容器。"""
        return _thaw_json(value)
