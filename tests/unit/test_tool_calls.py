"""工具调用协议的单元测试。"""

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

    assert call.arguments["options"] == {"enabled": True, "labels": ["a", "b"]}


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
