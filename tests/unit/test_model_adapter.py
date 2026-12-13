"""模型适配器协议与确定性测试替身的单元测试。"""

from collections.abc import Sequence

import pytest

from forge.models import FinishReason, Message, MessageRole, ModelResponse
from forge.runtime import ModelAdapter, ModelAdapterError, ToolSchema


def make_response(content: str) -> ModelResponse:
    return ModelResponse(
        message=Message(role=MessageRole.ASSISTANT, content=content),
        finish_reason=FinishReason.END_TURN,
    )


@pytest.mark.asyncio
async def test_scripted_adapter_implements_model_adapter_protocol(
    scripted_model_adapter_factory,
) -> None:
    adapter = scripted_model_adapter_factory([make_response("完成")])

    assert isinstance(adapter, ModelAdapter)


@pytest.mark.asyncio
async def test_scripted_adapter_returns_responses_in_order(
    scripted_model_adapter_factory,
) -> None:
    first = make_response("第一轮")
    second = make_response("第二轮")
    adapter = scripted_model_adapter_factory([first, second])
    messages = (Message(role=MessageRole.USER, content="开始"),)

    first_result = await adapter.generate(messages=messages)
    second_result = await adapter.generate(messages=messages)

    assert first_result is first
    assert second_result is second
    assert len(adapter.requests) == 2


@pytest.mark.asyncio
async def test_scripted_adapter_records_messages_and_tool_schemas(
    scripted_model_adapter_factory,
) -> None:
    adapter = scripted_model_adapter_factory([make_response("已记录")])
    messages = (Message(role=MessageRole.USER, content="读取 README"),)
    tools: Sequence[ToolSchema] = (
        {
            "name": "filesystem.read_file",
            "description": "读取工作区文件",
            "parameters": {
                "type": "object",
                "properties": {"path": {"type": "string"}},
                "required": ["path"],
                "additionalProperties": False,
            },
        },
    )

    await adapter.generate(messages=messages, tools=tools)

    recorded_messages, recorded_tools = adapter.requests[0]
    assert recorded_messages == messages
    assert recorded_tools[0]["name"] == "filesystem.read_file"
    assert recorded_tools[0]["parameters"]["required"] == ["path"]


@pytest.mark.asyncio
async def test_scripted_adapter_snapshots_tool_schemas(
    scripted_model_adapter_factory,
) -> None:
    adapter = scripted_model_adapter_factory([make_response("已记录")])
    tool = {
        "name": "filesystem.read_file",
        "parameters": {"type": "object", "properties": {}},
    }

    await adapter.generate(
        messages=(Message(role=MessageRole.USER, content="读取文件"),),
        tools=(tool,),
    )
    tool["name"] = "changed"

    assert adapter.requests[0][1][0]["name"] == "filesystem.read_file"


@pytest.mark.asyncio
async def test_scripted_adapter_fails_when_responses_are_exhausted(
    scripted_model_adapter_factory,
) -> None:
    adapter = scripted_model_adapter_factory([])
    messages = (Message(role=MessageRole.USER, content="开始"),)

    with pytest.raises(ModelAdapterError, match="没有剩余"):
        await adapter.generate(messages=messages)


@pytest.mark.asyncio
async def test_scripted_adapter_propagates_provider_errors(
    scripted_model_adapter_factory,
) -> None:
    failure = ModelAdapterError("供应商暂时不可用")
    adapter = scripted_model_adapter_factory([failure])

    with pytest.raises(ModelAdapterError, match="暂时不可用"):
        await adapter.generate(
            messages=(Message(role=MessageRole.USER, content="开始"),)
        )
