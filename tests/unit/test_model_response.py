"""模型响应协议的单元测试。"""

import pytest
from pydantic import ValidationError

from forge.models import (
    FinishReason,
    Message,
    MessageRole,
    ModelResponse,
    TokenUsage,
    ToolCall,
)


def test_model_response_accepts_assistant_message() -> None:
    response = ModelResponse(
        message=Message(role=MessageRole.ASSISTANT, content="你好"),
        finish_reason=FinishReason.END_TURN,
    )

    assert response.message.content == "你好"
    assert response.finish_reason is FinishReason.END_TURN


def test_model_response_rejects_non_assistant_message() -> None:
    with pytest.raises(ValidationError, match="必须是 assistant"):
        ModelResponse(
            message=Message(role=MessageRole.USER, content="你好"),
            finish_reason=FinishReason.END_TURN,
        )


def test_tool_calls_require_tool_calls_finish_reason() -> None:
    call = ToolCall(name="filesystem.read_file", arguments={"path": "README.md"})

    with pytest.raises(ValidationError, match="finish_reason 必须是 tool_calls"):
        ModelResponse(
            message=Message(role=MessageRole.ASSISTANT, tool_calls=(call,)),
            finish_reason=FinishReason.END_TURN,
        )


def test_tool_calls_finish_reason_requires_at_least_one_call() -> None:
    with pytest.raises(ValidationError, match="必须至少包含一个 ToolCall"):
        ModelResponse(
            message=Message(role=MessageRole.ASSISTANT, content="没有调用"),
            finish_reason=FinishReason.TOOL_CALLS,
        )


def test_model_response_preserves_multiple_tool_calls() -> None:
    calls = (
        ToolCall(name="filesystem.read_file", arguments={"path": "README.md"}),
        ToolCall(name="filesystem.list_dir", arguments={"path": "src"}),
    )
    response = ModelResponse(
        message=Message(role=MessageRole.ASSISTANT, tool_calls=calls),
        finish_reason=FinishReason.TOOL_CALLS,
    )

    assert response.message.tool_calls == calls


def test_refusal_cannot_include_tool_calls() -> None:
    call = ToolCall(name="filesystem.read_file", arguments={"path": "README.md"})

    with pytest.raises(ValidationError, match="拒绝响应不能同时包含"):
        ModelResponse(
            message=Message(role=MessageRole.ASSISTANT, tool_calls=(call,)),
            finish_reason=FinishReason.TOOL_CALLS,
            is_refusal=True,
        )


def test_refusal_can_be_a_normal_end_turn() -> None:
    response = ModelResponse(
        message=Message(role=MessageRole.ASSISTANT, content="我无法帮助执行该操作。"),
        finish_reason=FinishReason.END_TURN,
        is_refusal=True,
    )

    assert response.is_refusal is True


def test_token_usage_is_optional_and_accepts_partial_values() -> None:
    no_usage = ModelResponse(
        message=Message(role=MessageRole.ASSISTANT, content="你好"),
        finish_reason=FinishReason.END_TURN,
    )
    partial_usage = TokenUsage(input_tokens=12)

    assert no_usage.usage is None
    assert partial_usage.input_tokens == 12
    assert partial_usage.output_tokens is None


@pytest.mark.parametrize("field", ["input_tokens", "output_tokens"])
def test_token_usage_rejects_negative_counts(field: str) -> None:
    with pytest.raises(ValidationError):
        TokenUsage(**{field: -1})


@pytest.mark.parametrize("field", ["input_tokens", "output_tokens"])
def test_token_usage_rejects_boolean_counts(field: str) -> None:
    with pytest.raises(ValidationError):
        TokenUsage(**{field: True})


def test_source_id_is_optional_and_preserved() -> None:
    response = ModelResponse(
        message=Message(role=MessageRole.ASSISTANT, content="你好"),
        finish_reason=FinishReason.END_TURN,
        source_id="provider-response-123",
    )

    assert response.source_id == "provider-response-123"


def test_source_id_rejects_blank_value() -> None:
    with pytest.raises(ValidationError):
        ModelResponse(
            message=Message(role=MessageRole.ASSISTANT, content="你好"),
            finish_reason=FinishReason.END_TURN,
            source_id="  ",
        )


def test_model_response_rejects_unknown_fields() -> None:
    with pytest.raises(ValidationError):
        ModelResponse(
            message=Message(role=MessageRole.ASSISTANT, content="你好"),
            finish_reason=FinishReason.END_TURN,
            provider_payload={},
        )


def test_model_response_is_immutable() -> None:
    response = ModelResponse(
        message=Message(role=MessageRole.ASSISTANT, content="你好"),
        finish_reason=FinishReason.END_TURN,
    )

    with pytest.raises(ValidationError):
        response.is_refusal = True  # type: ignore[misc]


def test_model_response_is_json_serializable() -> None:
    response = ModelResponse(
        message=Message(role=MessageRole.ASSISTANT, content="你好"),
        finish_reason=FinishReason.END_TURN,
        usage=TokenUsage(input_tokens=10, output_tokens=5),
        source_id="provider-response-123",
    )
    data = response.model_dump(mode="json")

    assert data["finish_reason"] == "end_turn"
    assert data["message"]["role"] == "assistant"
    assert data["usage"]["input_tokens"] == 10
    assert data["source_id"] == "provider-response-123"


@pytest.mark.parametrize(
    "reason",
    [
        FinishReason.END_TURN,
        FinishReason.MAX_TOKENS,
        FinishReason.CONTENT_FILTER,
        FinishReason.UNKNOWN,
    ],
)
def test_non_tool_finish_reasons_accept_plain_assistant_message(
    reason: FinishReason,
) -> None:
    response = ModelResponse(
        message=Message(role=MessageRole.ASSISTANT, content="回复"),
        finish_reason=reason,
    )

    assert response.finish_reason is reason
