"""模型适配器与统一消息类型。"""

from forge.models.messages import Message, MessageRole
from forge.models.tool_calls import ToolCall
from forge.models.tool_results import ToolError, ToolResult

__all__ = ["Message", "MessageRole", "ToolCall", "ToolError", "ToolResult"]
