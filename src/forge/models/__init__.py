"""模型适配器与统一消息类型。"""

from forge.models.messages import Message, MessageRole
from forge.models.tool_calls import ToolCall

__all__ = ["Message", "MessageRole", "ToolCall"]
