"""供单元测试与集成测试复用的确定性测试替身。"""

from collections import deque
from collections.abc import Iterable, Mapping, Sequence
from copy import deepcopy
from typing import Any

import pytest
from pydantic import JsonValue

from forge.models.messages import Message
from forge.models.model_response import ModelResponse
from forge.runtime.model_adapter import ModelAdapterError, ToolSchema


class ScriptedModelAdapter:
    """按预设顺序返回模型响应，并记录每次请求。"""

    def __init__(self, responses: Iterable[ModelResponse | Exception]) -> None:
        self._responses = deque(responses)
        self.requests: list[
            tuple[tuple[Message, ...], tuple[dict[str, Any], ...]]
        ] = []

    async def generate(
        self,
        *,
        messages: Sequence[Message],
        tools: Sequence[ToolSchema] = (),
    ) -> ModelResponse:
        """记录请求并返回下一条预设响应。"""
        message_snapshot = tuple(messages)
        tool_snapshot = tuple(deepcopy(dict(tool)) for tool in tools)
        self.requests.append((message_snapshot, tool_snapshot))

        if not self._responses:
            raise ModelAdapterError("确定性模型没有剩余的预设响应")

        response = self._responses.popleft()
        if isinstance(response, Exception):
            raise response
        return response


@pytest.fixture
def scripted_model_adapter_factory():
    """提供确定性模型替身的构造器。"""
    return ScriptedModelAdapter
