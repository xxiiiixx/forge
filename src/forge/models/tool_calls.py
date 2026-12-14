"""定义模型供应商无关的工具调用协议。"""

import hashlib
import json
from collections.abc import Mapping
from uuid import UUID, uuid4

from pydantic import Field, JsonValue, field_serializer, field_validator

from forge._json import freeze_json, thaw_json
from forge.base import ImmutableModel
from forge.validation import validate_optional_non_blank, validate_trimmed_name


class ToolCall(ImmutableModel):
    """描述模型请求运行时执行的一次工具调用。"""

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
        return validate_trimmed_name(value)

    @field_validator("source_id")
    @classmethod
    def validate_source_id(cls, value: str | None) -> str | None:
        """如果提供供应商调用标识，则必须包含非空白字符。"""
        return validate_optional_non_blank(value, "source_id")

    @field_validator("arguments", mode="after")
    @classmethod
    def freeze_arguments(cls, value: Mapping[str, JsonValue]) -> Mapping[str, JsonValue]:
        """递归冻结参数，并拒绝 JSON 不支持的非有限浮点数。"""
        return freeze_json(value, "工具参数")

    @field_serializer("arguments", return_type=dict[str, JsonValue])
    def serialize_arguments(self, value: Mapping[str, JsonValue]) -> dict[str, JsonValue]:
        """序列化时恢复标准 JSON 对象，不暴露内部不可变容器。"""
        return thaw_json(value)


def arguments_sha256(call: ToolCall) -> str:
    """对规范化 JSON 参数计算摘要，恢复时用于校验调用内容未被替换。"""
    arguments = call.model_dump(mode="json")["arguments"]
    payload = json.dumps(
        arguments, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()
