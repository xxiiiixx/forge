"""工具定义与注册表的单元测试。"""

from math import inf, nan

import pytest
from pydantic import ValidationError

from forge.tools import (
    DuplicateToolError,
    ToolDefinition,
    ToolNotFoundError,
    ToolRegistry,
)


def make_tool(
    name: str = "filesystem.read_file",
    *,
    description: str = "读取工作区文件",
    parameters: dict | None = None,
    read_only: bool = False,
) -> ToolDefinition:
    """创建具有默认参数 Schema 的测试工具。"""
    schema = parameters if parameters is not None else {
        "type": "object",
        "properties": {
            "path": {"type": "string", "description": "文件路径"},
        },
        "required": ["path"],
        "additionalProperties": False,
    }
    return ToolDefinition(
        name=name,
        description=description,
        parameters=schema,
        read_only=read_only,
    )


def test_tool_definition_accepts_valid_object_schema() -> None:
    tool = make_tool()

    assert tool.name == "filesystem.read_file"
    assert tool.description == "读取工作区文件"
    assert tool.parameters["type"] == "object"
    assert tool.parameters["required"] == ("path",)


def test_tool_definition_defaults_to_serial_execution() -> None:
    assert make_tool().read_only is False


def test_tool_definition_can_explicitly_mark_read_only_tools() -> None:
    assert make_tool(read_only=True).read_only is True


def test_tool_definition_requires_boolean_read_only_flag() -> None:
    with pytest.raises(ValidationError):
        ToolDefinition(
            name="example.tool",
            description="示例工具",
            parameters={"type": "object"},
            read_only=1,
        )


@pytest.mark.parametrize("name", ["", " ", " filesystem.read_file"])
def test_tool_definition_rejects_invalid_name(name: str) -> None:
    with pytest.raises(ValidationError):
        make_tool(name)


def test_tool_definition_rejects_blank_description() -> None:
    with pytest.raises(ValidationError, match="工具描述不能为空"):
        make_tool(description="  ")


def test_tool_definition_rejects_unknown_fields() -> None:
    with pytest.raises(ValidationError):
        ToolDefinition(
            name="example.tool",
            description="示例工具",
            parameters={"type": "object"},
            handler=lambda: None,  # type: ignore[call-arg]
        )


@pytest.mark.parametrize(
    "parameters",
    [
        {},
        {"type": "string"},
        {"type": "array", "items": {"type": "string"}},
    ],
)
def test_tool_definition_requires_object_root_schema(parameters: dict) -> None:
    with pytest.raises(ValidationError, match="根 Schema 必须声明 type='object'"):
        make_tool(parameters=parameters)


def test_tool_definition_requires_properties_to_be_an_object() -> None:
    with pytest.raises(ValidationError, match="properties 必须是对象"):
        make_tool(parameters={"type": "object", "properties": []})


def test_tool_definition_requires_each_property_schema_to_be_an_object() -> None:
    with pytest.raises(ValidationError, match="Schema 必须是对象"):
        make_tool(parameters={"type": "object", "properties": {"path": "string"}})


@pytest.mark.parametrize(
    "required",
    [
        "path",
        [1],
        ["path", "path"],
    ],
)
def test_tool_definition_validates_required_names(required: object) -> None:
    with pytest.raises(ValidationError):
        make_tool(parameters={"type": "object", "required": required})


@pytest.mark.parametrize("additional", ["yes", 1, []])
def test_tool_definition_validates_additional_properties(additional: object) -> None:
    with pytest.raises(ValidationError, match="additionalProperties"):
        make_tool(
            parameters={
                "type": "object",
                "additionalProperties": additional,
            }
        )


@pytest.mark.parametrize("value", [nan, inf, -inf])
def test_tool_definition_rejects_non_finite_schema_numbers(value: float) -> None:
    with pytest.raises(ValidationError, match="必须是有限值"):
        make_tool(parameters={"type": "object", "minimum": value})


def test_tool_definition_freezes_nested_schema_values() -> None:
    tool = make_tool()

    with pytest.raises(TypeError):
        tool.parameters["new"] = "value"  # type: ignore[index]
    with pytest.raises(TypeError):
        tool.parameters["properties"]["path"]["type"] = "integer"  # type: ignore[index]
    with pytest.raises(TypeError):
        tool.parameters["required"][0] = "other"  # type: ignore[index]


def test_tool_definition_does_not_retain_mutable_input_references() -> None:
    source = {
        "type": "object",
        "properties": {
            "options": {
                "type": "object",
                "properties": {"enabled": {"type": "boolean"}},
            },
        },
    }
    tool = make_tool(parameters=source)

    source["properties"]["options"]["properties"]["enabled"]["type"] = "string"

    assert (
        tool.parameters["properties"]["options"]["properties"]["enabled"]["type"]
        == "boolean"
    )


def test_tool_definition_serializes_frozen_schema_as_json() -> None:
    tool = make_tool()

    exported = tool.model_dump(mode="json")

    assert exported["parameters"]["properties"]["path"]["type"] == "string"
    assert tool.model_dump_json()


def test_registry_registers_and_gets_tool() -> None:
    tool = make_tool()
    registry = ToolRegistry()

    registry.register(tool)

    assert registry.get(tool.name) is tool
    assert len(registry) == 1


def test_registry_rejects_non_tool_definition() -> None:
    registry = ToolRegistry()

    with pytest.raises(TypeError, match="ToolDefinition"):
        registry.register("filesystem.read_file")  # type: ignore[arg-type]


def test_registry_rejects_duplicate_name() -> None:
    registry = ToolRegistry([make_tool()])

    with pytest.raises(DuplicateToolError, match="已经注册"):
        registry.register(make_tool(description="另一个描述"))

    assert len(registry) == 1


def test_registry_constructor_rejects_duplicate_names() -> None:
    with pytest.raises(DuplicateToolError):
        ToolRegistry([make_tool(), make_tool()])


def test_registry_get_raises_for_unknown_name() -> None:
    with pytest.raises(ToolNotFoundError, match="未注册"):
        ToolRegistry().get("missing.tool")


def test_registry_unregisters_tool() -> None:
    registry = ToolRegistry([make_tool()])

    registry.unregister("filesystem.read_file")

    assert len(registry) == 0
    assert registry.list_tools() == ()


def test_registry_unregister_raises_for_unknown_name() -> None:
    with pytest.raises(ToolNotFoundError, match="未注册"):
        ToolRegistry().unregister("missing.tool")


def test_registry_list_tools_preserves_registration_order() -> None:
    first = make_tool("filesystem.read_file")
    second = make_tool("filesystem.list_directory")
    registry = ToolRegistry([first, second])

    assert registry.list_tools() == (first, second)


def test_registry_list_tools_returns_immutable_snapshot() -> None:
    registry = ToolRegistry([make_tool()])
    snapshot = registry.list_tools()

    assert isinstance(snapshot, tuple)
    assert isinstance(snapshot[0], ToolDefinition)


def test_registry_exports_model_adapter_schema_shape() -> None:
    registry = ToolRegistry([make_tool()])

    assert registry.schemas() == (
        {
            "name": "filesystem.read_file",
            "description": "读取工作区文件",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "文件路径"},
                },
                "required": ["path"],
                "additionalProperties": False,
            },
        },
    )


def test_registry_schema_exports_are_independent_snapshots() -> None:
    registry = ToolRegistry([make_tool()])

    first_export = registry.schemas()
    first_export[0]["parameters"]["properties"]["path"]["type"] = "integer"
    first_export[0]["name"] = "changed"

    second_export = registry.schemas()

    assert second_export[0]["name"] == "filesystem.read_file"
    assert second_export[0]["parameters"]["properties"]["path"]["type"] == "string"


def test_registry_preserves_order_after_unregister_and_register() -> None:
    first = make_tool("filesystem.read_file")
    second = make_tool("filesystem.list_directory")
    third = make_tool("code.search")
    registry = ToolRegistry([first, second])

    registry.unregister(first.name)
    registry.register(third)
    registry.register(first)

    assert tuple(tool.name for tool in registry.list_tools()) == (
        second.name,
        third.name,
        first.name,
    )


def test_registry_schemas_are_compatible_with_model_adapter_tool_input() -> None:
    from forge.runtime import ToolSchema

    schemas: tuple[ToolSchema, ...] = ToolRegistry([make_tool()]).schemas()

    assert schemas[0]["name"] == "filesystem.read_file"


def test_tool_definition_replay_safe_defaults_to_false() -> None:
    assert make_tool(read_only=True).replay_safe is False


def test_tool_definition_can_explicitly_declare_replay_safe() -> None:
    tool = ToolDefinition(
        name="filesystem.read_file",
        description="读取工作区文件",
        parameters={"type": "object"},
        replay_safe=True,
    )

    assert tool.replay_safe is True


def test_tool_definition_requires_boolean_replay_safe() -> None:
    with pytest.raises(ValidationError):
        ToolDefinition(
            name="example.tool",
            description="示例工具",
            parameters={"type": "object"},
            replay_safe=1,
        )


def test_registry_does_not_expose_replay_policy_to_model() -> None:
    tool = ToolDefinition(
        name="filesystem.read_file",
        description="读取工作区文件",
        parameters={"type": "object"},
        replay_safe=True,
    )
    schema = ToolRegistry([tool]).schemas()[0]

    assert "replay_safe" not in schema
    assert "read_only" not in schema
