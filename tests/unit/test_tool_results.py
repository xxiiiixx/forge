"""工具结果协议的单元测试。"""

from uuid import uuid4

import pytest
from pydantic import ValidationError

from forge.models import ToolError, ToolResult


def test_successful_tool_result() -> None:
    call_id = uuid4()
    result = ToolResult(
        tool_call_id=call_id,
        name="filesystem.read_file",
        content="文件内容",
    )
    assert result.tool_call_id == call_id
    assert result.error is None
    assert result.content == "文件内容"


def test_empty_string_is_a_valid_success_result() -> None:
    result = ToolResult(
        tool_call_id=uuid4(),
        name="filesystem.read_file",
        content="",
    )
    assert result.content == ""
    assert result.error is None


def test_failed_tool_result() -> None:
    call_id = uuid4()
    error = ToolError(code="permission_denied", message="当前工作区没有读取权限")
    result = ToolResult(
        tool_call_id=call_id,
        name="filesystem.read_file",
        error=error,
    )
    assert result.tool_call_id == call_id
    assert result.content is None
    assert result.error == error


def test_tool_result_requires_exactly_one_outcome() -> None:
    with pytest.raises(ValidationError, match="必须且只能包含"):
        ToolResult(tool_call_id=uuid4(), name="filesystem.read_file")
    with pytest.raises(ValidationError, match="必须且只能包含"):
        ToolResult(
            tool_call_id=uuid4(),
            name="filesystem.read_file",
            content="成功",
            error=ToolError(code="tool_error", message="失败"),
        )


def test_tool_result_rejects_empty_name() -> None:
    with pytest.raises(ValidationError):
        ToolResult(tool_call_id=uuid4(), name=" ", content="ok")


def test_tool_error_code_must_be_machine_readable() -> None:
    with pytest.raises(ValidationError):
        ToolError(code="Permission Denied", message="没有权限")


def test_tool_error_message_cannot_be_blank() -> None:
    with pytest.raises(ValidationError):
        ToolError(code="permission_denied", message="   ")


def test_tool_error_rejects_unknown_fields() -> None:
    with pytest.raises(ValidationError):
        ToolError(code="tool_error", message="失败", traceback="secret")


def test_tool_result_is_immutable() -> None:
    result = ToolResult(
        tool_call_id=uuid4(),
        name="filesystem.read_file",
        content="内容",
    )
    with pytest.raises(ValidationError):
        result.content = "修改"  # type: ignore[misc]


def test_tool_result_is_json_serializable() -> None:
    result = ToolResult(
        tool_call_id=uuid4(),
        name="filesystem.read_file",
        error=ToolError(code="not_found", message="文件不存在"),
    )
    data = result.model_dump(mode="json")
    assert data["tool_call_id"] == str(result.tool_call_id)
    assert data["error"]["code"] == "not_found"
