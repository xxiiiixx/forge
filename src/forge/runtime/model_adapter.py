"""与模型供应商无关的异步模型适配器协议。"""

from collections.abc import Mapping, Sequence
from typing import Protocol, runtime_checkable

from pydantic import JsonValue

from forge.models.messages import Message
from forge.models.model_response import ModelResponse

# ToolRegistry 提供的供应商无关工具定义，以 JSON Schema 描述参数。
ToolSchema = Mapping[str, JsonValue]


class ModelAdapterError(RuntimeError):
    """模型请求失败，或供应商响应无法转换为 Forge 协议。"""


@runtime_checkable
class ModelAdapter(Protocol):
    """将 Forge 消息与模型供应商 API 隔离的异步接口。"""

    async def generate(
        self,
        *,
        messages: Sequence[Message],
        tools: Sequence[ToolSchema] = (),
    ) -> ModelResponse:
        """生成一条完整响应；工具调用只作为请求返回，不在适配器内执行。

        适配器必须将供应商响应转换为 Forge 的 ModelResponse，并为每个
        ToolCall 生成 Forge 内部 ID，同时将供应商调用 ID 保存在 source_id。
        供应商请求或响应转换失败时抛出 ModelAdapterError。取消任务时必须
        传播 asyncio.CancelledError，不得将其包装成普通模型错误。
        """
        ...
