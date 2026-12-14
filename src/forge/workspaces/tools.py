"""将已授权工作区的只读能力暴露为 Agent 工具。"""

import asyncio
import json
from collections.abc import Mapping, MutableMapping
from uuid import UUID

from pydantic import JsonValue

from forge.tools import ToolDefinition, ToolHandler, ToolRegistry
from forge.workspaces.file_access import WorkspaceFileReader
from forge.workspaces.registry import WorkspaceRegistry


class WorkspaceToolset:
    """为 ToolDispatcher 注册工作区枚举和 UTF-8 文件读取工具。

    工具只公开 workspace_id 与显示名称，不向模型暴露本机绝对根路径。
    ToolDispatcher 仍负责执行授权；未配置 authorizer 时，调用继续默认拒绝。
    """

    LIST_TOOL_NAME = "workspace.list"
    READ_TOOL_NAME = "workspace.read_file"

    def __init__(
        self,
        workspace_registry: WorkspaceRegistry,
        *,
        max_read_bytes: int = WorkspaceFileReader._DEFAULT_MAX_READ_BYTES,
    ) -> None:
        if not isinstance(workspace_registry, WorkspaceRegistry):
            raise TypeError("workspace_registry 必须是 WorkspaceRegistry 实例")
        self._workspace_registry = workspace_registry
        self._file_reader = WorkspaceFileReader(
            workspace_registry,
            max_read_bytes=max_read_bytes,
        )

    @property
    def definitions(self) -> tuple[ToolDefinition, ...]:
        """返回工作区只读工具定义；两项工具均可安全重放。"""
        return (
            ToolDefinition(
                name=self.LIST_TOOL_NAME,
                description="列出当前已登记并授权的工作区，只返回工作区 ID 和显示名称。",
                parameters={
                    "type": "object",
                    "properties": {},
                    "required": [],
                    "additionalProperties": False,
                },
                read_only=True,
                replay_safe=True,
            ),
            ToolDefinition(
                name=self.READ_TOOL_NAME,
                description=(
                    "读取指定已授权工作区内的 UTF-8 文本文件。path 必须是工作区相对路径；"
                    "不能读取符号链接或特殊文件，内容受读取字节数限制。"
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "workspace_id": {
                            "type": "string",
                            "format": "uuid",
                            "minLength": 36,
                            "maxLength": 36,
                            "description": "由 workspace.list 返回的工作区 UUID",
                        },
                        "path": {
                            "type": "string",
                            "minLength": 1,
                            "maxLength": 4096,
                            "description": "工作区根目录内的相对文件路径",
                        },
                    },
                    "required": ["workspace_id", "path"],
                    "additionalProperties": False,
                },
                read_only=True,
                replay_safe=True,
            ),
        )

    def register(
        self,
        tool_registry: ToolRegistry,
        handlers: MutableMapping[str, ToolHandler],
    ) -> tuple[ToolDefinition, ...]:
        """将工具定义和异步处理函数注册到运行时共享的注册表与处理映射。"""
        if not isinstance(tool_registry, ToolRegistry):
            raise TypeError("tool_registry 必须是 ToolRegistry 实例")
        if not isinstance(handlers, MutableMapping):
            raise TypeError("handlers 必须是可变映射")

        definitions = self.definitions
        names = tuple(definition.name for definition in definitions)
        existing_tools = {tool.name for tool in tool_registry.list_tools()}
        collisions = existing_tools.intersection(names).union(set(handlers).intersection(names))
        if collisions:
            duplicate_names = ", ".join(sorted(collisions))
            raise ValueError(f"工作区工具名称已被占用：{duplicate_names}")

        async def list_workspaces(_arguments: Mapping[str, JsonValue]) -> str:
            """只向模型公开授权工作区 ID 和显示名称，不公开本机根路径。"""
            entries = [
                {
                    "workspace_id": str(workspace.workspace_id),
                    "name": workspace.name,
                }
                for workspace in self._workspace_registry.list()
            ]
            return json.dumps(entries, ensure_ascii=False, sort_keys=True)

        async def read_file(arguments: Mapping[str, JsonValue]) -> str:
            """在线程中执行有界文件读取，避免阻塞 AgentRuntime 事件循环。"""
            workspace_id_value = arguments.get("workspace_id")
            path_value = arguments.get("path")
            if not isinstance(workspace_id_value, str):
                raise ValueError("workspace_id 必须是 UUID 字符串")
            if not isinstance(path_value, str):
                raise ValueError("path 必须是字符串")
            try:
                workspace_id = UUID(workspace_id_value)
            except ValueError as error:
                raise ValueError("workspace_id 不是有效的 UUID") from error
            return await asyncio.to_thread(
                self._file_reader.read_text,
                workspace_id,
                path_value,
            )

        handler_map: dict[str, ToolHandler] = {
            self.LIST_TOOL_NAME: list_workspaces,
            self.READ_TOOL_NAME: read_file,
        }
        registered_names: list[str] = []
        added_handler_names: list[str] = []
        try:
            for definition in definitions:
                tool_registry.register(definition)
                registered_names.append(definition.name)
            for name, handler in handler_map.items():
                handlers[name] = handler
                added_handler_names.append(name)
        except Exception:
            for name in reversed(added_handler_names):
                handlers.pop(name, None)
            for name in reversed(registered_names):
                tool_registry.unregister(name)
            raise
        return definitions
