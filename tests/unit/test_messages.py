"""统一消息协议的单元测试。"""

from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4

import pytest
from pydantic import ValidationError

from forge.models import Message, MessageRole, ToolCall


def test_message_generates_id_and_utc_timestamp() -> None:
    message = Message(role=MessageRole.USER, content="你好")
    assert isinstance(message.id, UUID)
    assert message.created_at.tzinfo == timezone.utc


def test_message_accepts_role_string() -> None:
    message = Message(role="assistant", content="你好")
    assert message.role is MessageRole.ASSISTANT


def test_assistant_message_can_have_empty_content_for_tool_calls() -> None:
    message = Message(role=MessageRole.ASSISTANT)
    assert message.content is None


def test_system_and_user_messages_require_content() -> None:
    with pytest.raises(ValidationError):
        Message(role=MessageRole.SYSTEM)
    with pytest.raises(ValidationError):
        Message(role=MessageRole.USER)


def test_tool_message_requires_name_and_tool_call_id() -> None:
    with pytest.raises(ValidationError):
        Message(role=MessageRole.TOOL, content="结果")
    call_id = uuid4()
    message = Message(
        role=MessageRole.TOOL,
        content="执行完成",
        name="filesystem.read_file",
        tool_call_id=call_id,
    )
    assert message.name == "filesystem.read_file"
    assert message.tool_call_id == call_id


def test_tool_fields_are_rejected_for_non_tool_messages() -> None:
    with pytest.raises(ValidationError):
        Message(role=MessageRole.USER, content="你好", name="some-tool")


def test_naive_datetime_is_rejected() -> None:
    with pytest.raises(ValidationError, match="必须包含时区"):
        Message(role=MessageRole.USER, content="你好", created_at=datetime(2026, 1, 1))


def test_aware_datetime_is_normalized_to_utc() -> None:
    timestamp = datetime(2026, 1, 1, 8, tzinfo=timezone(timedelta(hours=8)))
    message = Message(role=MessageRole.USER, content="你好", created_at=timestamp)
    assert message.created_at == datetime(2026, 1, 1, tzinfo=timezone.utc)


def test_message_is_immutable() -> None:
    message = Message(role=MessageRole.USER, content="你好")
    with pytest.raises(ValidationError):
        message.content = "修改内容"  # type: ignore[misc]


def test_unknown_fields_are_rejected() -> None:
    with pytest.raises(ValidationError):
        Message(role=MessageRole.USER, content="你好", provider_payload={})


def test_message_is_json_serializable() -> None:
    message = Message(role=MessageRole.USER, content="你好")
    data = message.model_dump(mode="json")
    assert data["id"] == str(message.id)
    assert data["role"] == "user"
    assert data["created_at"].endswith("Z")


def test_assistant_message_can_contain_multiple_tool_calls() -> None:
    first = ToolCall(name="filesystem.read_file", arguments={"path": "README.md"})
    second = ToolCall(name="filesystem.list_dir", arguments={"path": "src"})
    message = Message(role=MessageRole.ASSISTANT, tool_calls=(first, second))
    assert message.content is None
    assert len(message.tool_calls) == 2
    assert message.tool_calls[0].id == first.id


def test_non_assistant_message_cannot_contain_tool_calls() -> None:
    call = ToolCall(name="filesystem.read_file", arguments={"path": "README.md"})
    with pytest.raises(ValidationError, match="只能用于 role=assistant"):
        Message(role=MessageRole.USER, content="你好", tool_calls=(call,))


def test_message_tool_call_id_uses_internal_uuid() -> None:
    call = ToolCall(name="filesystem.read_file", arguments={"path": "README.md"})
    message = Message(
        role=MessageRole.TOOL,
        content="文件内容",
        name=call.name,
        tool_call_id=call.id,
    )
    assert message.tool_call_id == call.id


def test_tool_message_cannot_contain_tool_calls() -> None:
    call = ToolCall(name="filesystem.read_file", arguments={"path": "README.md"})
    with pytest.raises(ValidationError, match="不能包含 tool_calls"):
        Message(
            role=MessageRole.TOOL,
            content="结果",
            name=call.name,
            tool_call_id=call.id,
            tool_calls=(call,),
        )


def test_tool_message_can_mark_error() -> None:
    call_id = uuid4()
    message = Message(
        role=MessageRole.TOOL,
        content='{"code":"permission_denied","message":"无权读取"}',
        name="filesystem.read_file",
        tool_call_id=call_id,
        is_error=True,
    )
    assert message.is_error is True


def test_non_tool_message_cannot_mark_error() -> None:
    with pytest.raises(ValidationError, match="is_error 只能用于"):
        Message(role=MessageRole.ASSISTANT, content="失败", is_error=True)


def test_tool_message_requires_content_even_for_errors() -> None:
    with pytest.raises(ValidationError, match="必须提供 content"):
        Message(
            role=MessageRole.TOOL,
            name="filesystem.read_file",
            tool_call_id=uuid4(),
            is_error=True,
        )
