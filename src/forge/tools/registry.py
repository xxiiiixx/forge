"""定义不可变工具描述，并管理运行时可用的工具集合。"""

from collections.abc import Iterable, Mapping
from math import isfinite
from types import MappingProxyType
from typing import Any

from pydantic import Field, JsonValue, field_serializer, field_validator

from forge.base import ImmutableModel
from forge.validation import validate_non_blank, validate_trimmed_name


def _freeze_json(value: Any) -> Any:
    """递归冻结 JSON 对象，并拒绝 JSON 不支持的非有限浮点数。"""
    if isinstance(value, Mapping):
        return MappingProxyType({key: _freeze_json(item) for key, item in value.items()})
    if isinstance(value, (list, tuple)):
        return tuple(_freeze_json(item) for item in value)
    if isinstance(value, float) and not isfinite(value):
        raise ValueError("JSON Schema 中的浮点数必须是有限值")
    return value


def _thaw_json(value: Any) -> Any:
    """将内部不可变 JSON 容器转换为可独立修改的字典和列表。"""
    if isinstance(value, Mapping):
        return {key: _thaw_json(item) for key, item in value.items()}
    if isinstance(value, (tuple, list)):
        return [_thaw_json(item) for item in value]
    return value


class ToolDefinition(ImmutableModel):
    """描述一个工具对模型公开的名称、用途和参数 JSON Schema。

    ToolDefinition 只描述工具契约，不包含可执行函数、权限或运行状态。
    read_only 是运行时并发安全提示；replay_safe 是崩溃恢复策略，只有明确保证重复调用
    不会造成额外副作用的工具才能设为 True。两者相互独立，默认均为 False。
    """

    name: str = Field(
        min_length=1,
        max_length=256,
        description="工具注册名称，必须唯一且不能包含首尾空白",
    )
    description: str = Field(
        min_length=1,
        max_length=4000,
        description="向模型说明工具用途的文本",
    )
    parameters: Mapping[str, JsonValue] = Field(
        description="根类型为 object 的 JSON Schema 参数定义",
    )
    read_only: bool = Field(
        default=False,
        strict=True,
        description="工具是否明确无副作用，可与其他只读工具并发执行",
    )
    replay_safe: bool = Field(
        default=False,
        strict=True,
        description="执行结果未知时是否允许再次调用；必须由工具实现者明确保证重放安全",
    )

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str) -> str:
        """工具名称不能为空，也不能包含首尾空白。"""
        return validate_trimmed_name(value)

    @field_validator("description")
    @classmethod
    def validate_description(cls, value: str) -> str:
        """工具描述不能只有空白字符。"""
        return validate_non_blank(value, "description", message="工具描述不能为空")

    @field_validator("parameters", mode="after")
    @classmethod
    def validate_and_freeze_parameters(
        cls,
        value: Mapping[str, JsonValue],
    ) -> Mapping[str, JsonValue]:
        """校验函数参数 Schema 的基础结构，再递归冻结全部嵌套值。"""
        if value.get("type") != "object":
            raise ValueError("工具 parameters 的根 Schema 必须声明 type='object'")

        properties = value.get("properties")
        if properties is not None:
            if not isinstance(properties, Mapping):
                raise ValueError("JSON Schema 的 properties 必须是对象")
            for name, property_schema in properties.items():
                if not isinstance(property_schema, Mapping):
                    raise ValueError(f"参数 {name!r} 的 Schema 必须是对象")

        required = value.get("required")
        if required is not None:
            if not isinstance(required, (list, tuple)):
                raise ValueError("JSON Schema 的 required 必须是字符串数组")
            if any(not isinstance(name, str) for name in required):
                raise ValueError("JSON Schema 的 required 只能包含字符串")
            if len(set(required)) != len(required):
                raise ValueError("JSON Schema 的 required 不能包含重复名称")

        additional_properties = value.get("additionalProperties")
        if additional_properties is not None and not isinstance(
            additional_properties,
            (bool, Mapping),
        ):
            raise ValueError("JSON Schema 的 additionalProperties 必须是布尔值或对象")

        return _freeze_json(value)

    @field_serializer("parameters", return_type=dict[str, JsonValue])
    def serialize_parameters(
        self,
        value: Mapping[str, JsonValue],
    ) -> dict[str, JsonValue]:
        """序列化时输出标准 JSON 容器，不暴露内部不可变对象。"""
        return _thaw_json(value)


class ToolRegistryError(Exception):
    """工具注册表操作失败。"""


class DuplicateToolError(ToolRegistryError, ValueError):
    """注册表中已经存在同名工具。"""


class ToolNotFoundError(ToolRegistryError, LookupError):
    """注册表中不存在指定名称的工具。"""


class ToolRegistry:
    """按注册顺序管理工具定义，并生成可交给 ModelAdapter 的 schema 快照。

    注册表只管理工具元数据，不执行工具、不校验实际调用参数，也不处理权限。
    建议在运行开始前完成注册；运行过程中如需变更，应由上层协调调用时机。
    """

    def __init__(self, tools: Iterable[ToolDefinition] = ()) -> None:
        self._tools: dict[str, ToolDefinition] = {}
        for tool in tools:
            self.register(tool)

    def register(self, tool: ToolDefinition) -> None:
        """注册工具；同名工具必须显式注销后才能替换。"""
        if not isinstance(tool, ToolDefinition):
            raise TypeError("tool 必须是 ToolDefinition 实例")
        if tool.name in self._tools:
            raise DuplicateToolError(f"工具 {tool.name!r} 已经注册")
        self._tools[tool.name] = tool

    def unregister(self, name: str) -> None:
        """注销工具；名称不存在时抛出 ToolNotFoundError。"""
        validate_trimmed_name(name)
        try:
            del self._tools[name]
        except KeyError:
            raise ToolNotFoundError(f"工具 {name!r} 未注册") from None

    def get(self, name: str) -> ToolDefinition:
        """按名称获取不可变工具定义。"""
        validate_trimmed_name(name)
        try:
            return self._tools[name]
        except KeyError:
            raise ToolNotFoundError(f"工具 {name!r} 未注册") from None

    def list_tools(self) -> tuple[ToolDefinition, ...]:
        """按注册顺序返回工具定义快照。"""
        return tuple(self._tools.values())

    def schemas(self) -> tuple[dict[str, JsonValue], ...]:
        """导出 ModelAdapter 可直接使用的工具定义副本。

        每次调用都会创建独立的字典和嵌套 JSON 容器；调用方修改返回值不会
        改变注册表中的 ToolDefinition，也不会影响之后生成的 schema 快照。
        read_only 和 replay_safe 都是运行时元数据，不会暴露给模型供应商。
        """
        return tuple(
            {
                "name": tool.name,
                "description": tool.description,
                "parameters": _thaw_json(tool.parameters),
            }
            for tool in self._tools.values()
        )

    def __len__(self) -> int:
        """返回当前注册的工具数量。"""
        return len(self._tools)
