"""工具调用协议的单元测试。"""

from math import inf, nan
from uuid import UUID

import pytest
from pydantic import ValidationError

from forge.models import ToolCall


def test_tool_call_generates_internal_uuid() -> None:
    call = ToolCall(name="filesystem.read_file", arguments={"path": "README.md"})

    assert isinstance(call.id, UUID)


def test_tool_call_preserves_provider_source_id() -> None:
    call = ToolCall(
        name="filesystem.read_file",
        arguments={"path": "README.md"},
        source_id="provider-call-123",
    )

    assert call.source_id == "provider-call-123"


def test_tool_call_does_not_require_source_id() -> None:
    call = ToolCall(name="filesystem.list_dir", arguments={})

    assert call.source_id is None


def test_tool_call_accepts_nested_json_arguments() -> None:
    call = ToolCall(
        name="example.process",
        arguments={"options": {"enabled": True, "labels": ["a", "b"]}},
    )

    assert call.model_dump(mode="json")["arguments"]["options"] == {
        "enabled": True,
        "labels": ["a", "b"],
    }


def test_tool_call_requires_object_arguments() -> None:
    with pytest.raises(ValidationError):
        ToolCall.model_validate(
            {"name": "example.process", "arguments": ["not", "an", "object"]}
        )


def test_tool_call_rejects_non_json_argument_values() -> None:
    with pytest.raises(ValidationError):
        ToolCall(name="example.process", arguments={"invalid": {1, 2, 3}})


def test_tool_call_rejects_empty_name() -> None:
    with pytest.raises(ValidationError):
        ToolCall(name="   ", arguments={})


def test_tool_call_rejects_whitespace_around_name() -> None:
    with pytest.raises(ValidationError):
        ToolCall(name=" filesystem.read_file ", arguments={})


def test_tool_call_rejects_blank_source_id() -> None:
    with pytest.raises(ValidationError):
        ToolCall(name="example.process", arguments={}, source_id="  ")


def test_tool_call_rejects_unknown_fields() -> None:
    with pytest.raises(ValidationError):
        ToolCall(name="example.process", arguments={}, provider_payload={})


def test_tool_call_is_json_serializable() -> None:
    call = ToolCall(
        name="filesystem.read_file",
        arguments={"path": "README.md"},
        source_id="provider-call-123",
    )
    data = call.model_dump(mode="json")

    assert data["id"] == str(call.id)
    assert data["name"] == "filesystem.read_file"
    assert data["source_id"] == "provider-call-123"



def test_tool_call_arguments_are_deeply_immutable() -> None:
    call = ToolCall(
        name="example.process",
        arguments={"options": {"labels": ["first", "second"]}},
    )

    with pytest.raises(TypeError):
        call.arguments["new_key"] = "value"  # type: ignore[index]
    with pytest.raises(TypeError):
        call.arguments["options"]["new_key"] = "value"  # type: ignore[index]
    with pytest.raises(TypeError):
        call.arguments["options"]["labels"][0] = "changed"  # type: ignore[index]


def test_tool_call_rejects_non_finite_float_arguments() -> None:
    for value in (nan, inf, -inf):
        with pytest.raises(ValidationError, match="必须是有限值"):
            ToolCall(name="example.process", arguments={"value": value})


def test_tool_call_serializes_frozen_nested_arguments_as_json() -> None:
    call = ToolCall(
        name="example.process",
        arguments={"options": {"enabled": True, "labels": ["a", "b"]}},
    )

    data = call.model_dump(mode="json")

    assert data["arguments"] == {"options": {"enabled": True, "labels": ["a", "b"]}}
    assert call.model_dump_json()
    assert call.model_json_schema()["properties"]["arguments"]["type"] == "object"


def test_tool_call_does_not_retain_mutable_input_or_output_references() -> None:
    source = {"nested": {"labels": ["first"]}}
    call = ToolCall(name="example.process", arguments=source)

    source["nested"]["labels"].append("changed")
    assert call.model_dump(mode="json")["arguments"]["nested"]["labels"] == ["first"]

    exported = call.model_dump(mode="json")
    exported["arguments"]["nested"]["labels"].append("also changed")
    assert call.model_dump(mode="json")["arguments"]["nested"]["labels"] == ["first"]
