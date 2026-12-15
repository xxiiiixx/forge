"""校验、授权并执行模型提出的工具调用。"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping, Sequence
from math import isfinite
from typing import TYPE_CHECKING, cast
from uuid import UUID

from jsonschema import Draft202012Validator
from jsonschema.exceptions import ValidationError
from pydantic import Field, JsonValue

from forge.base import ImmutableModel
from forge.models import (
    PermissionRequestBinding,
    RunState,
    RunStatus,
    ToolCall,
    ToolError,
    ToolResult,
)
from forge.security.permissions import PermissionAction, PermissionDecision, PermissionEngine
from forge.tools.registry import ToolDefinition, ToolNotFoundError, ToolRegistry

if TYPE_CHECKING:
    from forge.runtime.stop_controller import StopController


# 工具必须显式提供异步处理函数；同步阻塞工作应由工具后端自行移入线程或子进程。
ToolHandler = Callable[[Mapping[str, JsonValue]], Awaitable[str]]


class ToolExecutionContext(ImmutableModel):
    """由调度器注入的可信调用上下文；不得从模型参数中构造。"""

    run_id: UUID = Field(description="当前运行任务标识")
    tool_call_id: UUID = Field(description="当前 Forge 工具调用标识")
    tool_name: str = Field(min_length=1, max_length=256, description="当前工具注册名称")


ContextualToolHandler = Callable[[Mapping[str, JsonValue], ToolExecutionContext], Awaitable[str]]
# 旧式授权回调只回答是否允许；新项目应优先使用 PermissionEngine。
ToolAuthorizer = Callable[[RunState, ToolDefinition, ToolCall], bool]
# 在处理函数即将启动前同步持久化执行边界；回调失败时绝不调用处理函数。
ToolExecutionStarted = Callable[[ToolCall], None]


def _reject_remote_references(value: object) -> None:
    """拒绝远程 JSON Schema 引用，避免参数校验触发不受控的网络访问。"""
    if isinstance(value, Mapping):
        for keyword in ("$ref", "$dynamicRef"):
            reference = value.get(keyword)
            if isinstance(reference, str) and not reference.startswith("#"):
                raise ValueError("工具 JSON Schema 只允许本地引用")
        for nested in value.values():
            _reject_remote_references(nested)
    elif isinstance(value, (list, tuple)):
        for nested in value:
            _reject_remote_references(nested)


class ToolDispatcher:
    """按注册定义执行工具，并将所有结果规范化为 ToolResult。

    默认拒绝未配置授权策略的调用。工具输出只作为不可信数据返回，不会被解释为指令。
    调度器不修改 RunState，也不保存工具结果；可在处理函数启动前调用
    on_execution_started 钩子，由运行时协调器持久化执行边界。
    """

    def __init__(
        self,
        registry: ToolRegistry,
        handlers: Mapping[str, ToolHandler],
        *,
        contextual_handlers: Mapping[str, ContextualToolHandler] | None = None,
        authorizer: ToolAuthorizer | None = None,
        permission_engine: PermissionEngine | None = None,
        stop_controller: StopController | None = None,
        tool_timeout_seconds: float = 30.0,
    ) -> None:
        # 避免独立导入沙盒时通过 runtime.__init__ 循环加载 ToolDispatcher。
        from forge.runtime.stop_controller import StopController

        if not isinstance(registry, ToolRegistry):
            raise TypeError("registry 必须是 ToolRegistry 实例")
        if isinstance(tool_timeout_seconds, bool) or not isinstance(
            tool_timeout_seconds, (int, float)
        ):
            raise TypeError("tool_timeout_seconds 必须是正数")
        if not isfinite(float(tool_timeout_seconds)) or tool_timeout_seconds <= 0:
            raise ValueError("tool_timeout_seconds 必须是有限的正数")

        copied_handlers: dict[str, ToolHandler] = {}
        for name, handler in handlers.items():
            if not isinstance(name, str) or not name.strip() or name != name.strip():
                raise ValueError("处理函数映射中的工具名称不能为空或包含首尾空白")
            if not callable(handler):
                raise TypeError(f"工具 {name!r} 的处理函数必须可调用")
            copied_handlers[name] = handler

        copied_contextual_handlers: dict[str, ContextualToolHandler] = {}
        for name, handler in (contextual_handlers or {}).items():
            if not isinstance(name, str) or not name.strip() or name != name.strip():
                raise ValueError("上下文处理函数映射中的工具名称不能为空或包含首尾空白")
            if not callable(handler):
                raise TypeError(f"上下文工具 {name!r} 的处理函数必须可调用")
            if name in copied_handlers:
                raise ValueError(f"工具 {name!r} 不能同时使用普通和上下文处理函数")
            copied_contextual_handlers[name] = handler

        if authorizer is not None and not callable(authorizer):
            raise TypeError("authorizer 必须可调用")
        if permission_engine is not None and not isinstance(permission_engine, PermissionEngine):
            raise TypeError("permission_engine 必须是 PermissionEngine 实例")

        self._registry = registry
        self._handlers = copied_handlers
        self._contextual_handlers = copied_contextual_handlers
        self._authorizer = authorizer
        self._permission_engine = permission_engine
        self._stop_controller = stop_controller or StopController()
        self._tool_timeout_seconds = float(tool_timeout_seconds)

    @property
    def registry(self) -> ToolRegistry:
        """返回本调度器使用的注册表，供 AgentRuntime 导出同一份工具契约。"""
        return self._registry

    @property
    def permission_engine(self) -> PermissionEngine | None:
        """返回可选的确定性权限引擎，供 AgentRuntime 协调审批流程。"""
        return self._permission_engine

    def evaluate_permission(self, state: RunState, call: ToolCall) -> PermissionDecision | None:
        """评估已注册工具的权限；未配置引擎或工具不存在时返回 None。"""
        if self._permission_engine is None:
            return None
        try:
            tool = self._registry.get(call.name)
        except ToolNotFoundError:
            return None
        return self._permission_engine.evaluate(state, tool, call)

    @property
    def stop_controller(self) -> StopController:
        """返回本调度器使用的停止控制器，确保模型与工具共用预算时钟。"""
        return self._stop_controller

    async def dispatch(
        self,
        state: RunState,
        tool_calls: Sequence[ToolCall],
        *,
        on_execution_started: ToolExecutionStarted | None = None,
        budget_prechecked: bool = False,
        approved_permissions: Mapping[UUID, PermissionRequestBinding] | None = None,
    ) -> tuple[ToolResult, ...]:
        """执行一批工具调用，并按原始调用顺序返回规范化结果。

        on_execution_started 在处理函数启动前同步执行；回调异常会阻止处理函数启动。
        budget_prechecked 仅供已完成整批预算预检和调用数量预留的上层运行时使用。
        只有批次内所有工具都明确标记为 read_only 且存在处理函数时，才允许
        在 max_concurrent_tools 限制内并发执行。只要包含写操作或未知工具，
        整批就按原顺序串行执行，避免读写竞争和修改操作之间的竞态。
        """
        if not isinstance(state, RunState):
            raise TypeError("state 必须是 RunState 实例")
        if state.status != RunStatus.RUNNING:
            raise ValueError("只有 running 状态的任务才能调度工具")

        calls = tuple(tool_calls)
        if any(not isinstance(call, ToolCall) for call in calls):
            raise TypeError("tool_calls 中的每一项都必须是 ToolCall")
        if on_execution_started is not None and not callable(on_execution_started):
            raise TypeError("on_execution_started 必须可调用")
        if not isinstance(budget_prechecked, bool):
            raise TypeError("budget_prechecked 必须是布尔值")
        if approved_permissions is not None and not isinstance(approved_permissions, Mapping):
            raise TypeError("approved_permissions 必须是 ToolCall ID 到审批绑定的映射")
        approval_bindings = dict(approved_permissions or {})
        if any(
            not isinstance(call_id, UUID) or not isinstance(binding, PermissionRequestBinding)
            for call_id, binding in approval_bindings.items()
        ):
            raise TypeError("approved_permissions 中的键和值类型无效")
        if not calls:
            return ()

        call_ids = [call.id for call in calls]
        if len(call_ids) != len(set(call_ids)):
            raise ValueError("同一批工具调用不能包含重复的 ToolCall ID")
        if not set(approval_bindings).issubset(call_ids):
            raise ValueError("审批绑定只能对应本次调度批次中的 ToolCall ID")

        # 在启动任何工具前一次性预检整批次数，超限时不会产生部分副作用。
        if not budget_prechecked:
            self._stop_controller.check_before_tool_call(state, requested_count=len(calls))

        parallel_safe = all(self._can_run_in_parallel(call) for call in calls)
        if not parallel_safe or state.budget.max_concurrent_tools == 1:
            results = []
            for call in calls:
                results.append(
                    await self._dispatch_one(
                        state,
                        call,
                        on_execution_started=on_execution_started,
                        approved_binding=approval_bindings.get(call.id),
                    )
                )
            return tuple(results)

        semaphore = asyncio.Semaphore(state.budget.max_concurrent_tools)

        async def dispatch_limited(call: ToolCall) -> ToolResult:
            async with semaphore:
                return await self._dispatch_one(
                    state,
                    call,
                    on_execution_started=on_execution_started,
                    approved_binding=approval_bindings.get(call.id),
                )

        # gather 按输入顺序返回结果，即使只读工具完成顺序不同也不会打乱对话关联。
        return tuple(await asyncio.gather(*(dispatch_limited(call) for call in calls)))

    def _can_run_in_parallel(self, call: ToolCall) -> bool:
        """只有明确无副作用且有处理函数的工具才进入并发批次。"""
        try:
            tool = self._registry.get(call.name)
        except ToolNotFoundError:
            return False
        return tool.read_only and (
            call.name in self._handlers or call.name in self._contextual_handlers
        )

    def argument_error(self, call: ToolCall) -> ToolResult | None:
        """审批前和执行前使用同一份参数契约，失败时只返回工具错误。"""
        try:
            tool = self._registry.get(call.name)
        except ToolNotFoundError:
            return self._error(call, "tool_not_found", "请求的工具未注册")
        schema = cast(dict[str, JsonValue], tool.model_dump(mode="python")["parameters"])
        arguments = cast(dict[str, JsonValue], call.model_dump(mode="python")["arguments"])
        try:
            _reject_remote_references(schema)
            Draft202012Validator.check_schema(schema)
            validator = Draft202012Validator(schema)
            validator.validate(arguments)
        except ValidationError:
            return self._error(call, "invalid_tool_arguments", "工具参数不符合声明的 JSON Schema")
        except Exception:
            # 无效 Schema、无法解析的引用或校验器错误都必须 fail closed。
            return self._error(call, "invalid_tool_schema", "工具参数 Schema 无效或无法安全解析")
        return None

    async def _dispatch_one(
        self,
        state: RunState,
        call: ToolCall,
        *,
        on_execution_started: ToolExecutionStarted | None = None,
        approved_binding: PermissionRequestBinding | None = None,
    ) -> ToolResult:
        """执行单次调用；预期的工具错误转换为稳定机器码，不泄露内部异常。"""
        try:
            tool = self._registry.get(call.name)
        except ToolNotFoundError:
            return self._error(call, "tool_not_found", "请求的工具未注册")

        handler = self._handlers.get(call.name)
        contextual_handler = self._contextual_handlers.get(call.name)
        if handler is None and contextual_handler is None:
            return self._error(call, "tool_unavailable", "工具已注册，但没有可用的执行处理函数")

        if self._permission_engine is not None:
            try:
                decision = self._permission_engine.evaluate(state, tool, call)
            except Exception:
                return self._error(call, "authorization_failed", "工具权限策略评估失败，已拒绝执行")

            if decision.action == PermissionAction.DENY:
                return self._error(call, "permission_denied", decision.reason)
            if decision.action == PermissionAction.REQUIRE_APPROVAL:
                if approved_binding is None:
                    invalid = self.argument_error(call)
                    if invalid is not None:
                        return invalid
                    return self._error(call, "approval_required", decision.reason)
                if approved_binding != decision.approval_binding:
                    return self._error(
                        call, "approval_binding_mismatch", "审批绑定与当前工具调用或权限策略不一致"
                    )
            elif approved_binding is not None:
                return self._error(
                    call, "approval_binding_unexpected", "当前策略不需要审批，拒绝使用额外审批凭据"
                )
        elif approved_binding is not None:
            return self._error(
                call, "approval_unavailable", "未配置 PermissionEngine，不能验证审批凭据"
            )
        elif self._authorizer is None:
            return self._error(call, "permission_denied", "未配置授权策略，默认拒绝执行")

        # 旧式 authorizer 在 PermissionEngine 之外只能进一步收紧权限，不能覆盖其拒绝。
        if self._authorizer is not None:
            try:
                allowed = self._authorizer(state, tool, call)
            except Exception:
                return self._error(call, "authorization_failed", "工具授权检查失败，已拒绝执行")
            if allowed is not True:
                return self._error(call, "permission_denied", "工具调用未获得执行授权")

        invalid = self.argument_error(call)
        if invalid is not None:
            return invalid
        arguments = cast(dict[str, JsonValue], call.model_dump(mode="python")["arguments"])

        # 必须先将执行边界写入持久化日志，再调用可能产生外部副作用的处理函数。
        # 回调异常向上传播，确保数据库不可用时不会继续执行工具。
        if on_execution_started is not None:
            on_execution_started(call)

        try:
            async with asyncio.timeout(self._tool_timeout_seconds):
                if contextual_handler is not None:
                    context = ToolExecutionContext(
                        run_id=state.run_id, tool_call_id=call.id, tool_name=call.name
                    )
                    output = await contextual_handler(arguments, context)
                else:
                    output = await handler(arguments)
        except TimeoutError:
            return self._error(call, "tool_timeout", "工具执行超过允许的时间")
        except asyncio.CancelledError:
            # 取消必须传播给上层，不能伪装成普通工具失败。
            raise
        except Exception:
            # 不把异常原文返回给模型，避免泄露本机路径、凭据或内部实现细节。
            return self._error(call, "tool_execution_failed", "工具执行失败，请检查受控日志")

        if not isinstance(output, str):
            return self._error(call, "invalid_tool_output", "工具处理函数必须返回文本")

        try:
            output_size = len(output.encode("utf-8"))
        except UnicodeEncodeError:
            return self._error(call, "invalid_tool_output", "工具输出不是有效的 UTF-8 文本")

        if output_size > state.budget.max_tool_output_bytes:
            return self._error(
                call,
                "tool_output_too_large",
                f"工具输出超过 {state.budget.max_tool_output_bytes} 字节限制",
            )

        return ToolResult(tool_call_id=call.id, name=call.name, content=output)

    @staticmethod
    def _error(call: ToolCall, code: str, message: str) -> ToolResult:
        """构建与原始调用关联的结构化失败结果。"""
        return ToolResult(
            tool_call_id=call.id, name=call.name, error=ToolError(code=code, message=message)
        )
