"""工具调度器的参数校验、授权、执行和资源限制测试。"""

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from forge.models import RunBudget, RunState, RunStatus, ToolCall
from forge.runtime import StopController, StopRequested
from forge.security import PermissionAction, PermissionEngine, PermissionPolicy, PermissionRule
from forge.tools import ToolDefinition, ToolDispatcher, ToolRegistry

CREATED = datetime(2026, 12, 13, 10, 0, tzinfo=UTC)
STARTED = CREATED + timedelta(seconds=1)


def make_tool(
    name: str = "filesystem.read_file",
    *,
    read_only: bool = False,
    parameters: dict[str, Any] | None = None,
) -> ToolDefinition:
    """创建测试工具定义；默认参数要求 path 字段。"""
    schema = parameters if parameters is not None else {
        "type": "object",
        "properties": {"path": {"type": "string"}},
        "required": ["path"],
        "additionalProperties": False,
    }
    return ToolDefinition(
        name=name,
        description="测试工具",
        parameters=schema,
        read_only=read_only,
    )


def make_call(
    name: str = "filesystem.read_file",
    *,
    arguments: dict[str, Any] | None = None,
) -> ToolCall:
    """创建测试工具调用。"""
    return ToolCall(
        name=name,
        arguments=arguments if arguments is not None else {"path": "README.md"},
    )


def make_state(**overrides: Any) -> RunState:
    """创建具有明确资源预算的排队任务快照。"""
    values: dict[str, Any] = {
        "session_id": "00000000-0000-0000-0000-000000000001",
        "budget": RunBudget(
            max_model_steps=5,
            max_runtime_seconds=60,
            max_tool_calls=10,
            max_concurrent_tools=2,
            max_tool_output_bytes=1024,
        ),
        "created_at": CREATED,
        "updated_at": CREATED,
    }
    values.update(overrides)
    return RunState.model_validate(values)


def running_state(**overrides: Any) -> RunState:
    """构造已开始执行的任务快照。"""
    return make_state(**overrides).transition(RunStatus.RUNNING, at=STARTED)


def allow_all(state: RunState, tool: ToolDefinition, call: ToolCall) -> bool:
    """测试中显式允许工具执行。"""
    return True


def fixed_stop_controller() -> StopController:
    """使用固定 UTC 时间，避免测试依赖机器当前时钟。"""
    return StopController(clock=lambda: STARTED + timedelta(seconds=1))


def make_dispatcher(
    tools: tuple[ToolDefinition, ...] | list[ToolDefinition],
    handlers: dict[str, Any],
    *,
    authorizer=allow_all,
    timeout: float = 1.0,
    permission_engine: PermissionEngine | None = None,
) -> ToolDispatcher:
    return ToolDispatcher(
        ToolRegistry(tools),
        handlers,
        authorizer=authorizer,
        permission_engine=permission_engine,
        stop_controller=fixed_stop_controller(),
        tool_timeout_seconds=timeout,
    )


def make_permission_engine(action: PermissionAction) -> PermissionEngine:
    """创建只针对测试工具名的显式权限策略。"""
    return PermissionEngine(
        PermissionPolicy(
            rules=(
                PermissionRule(
                    tool_name="filesystem.read_file",
                    action=action,
                    reason=f"测试策略：{action.value}",
                ),
            )
        )
    )


@pytest.mark.asyncio
async def test_permission_engine_allows_execution_without_legacy_authorizer() -> None:
    async def handler(arguments):
        return "allowed"

    dispatcher = make_dispatcher(
        [make_tool()],
        {"filesystem.read_file": handler},
        authorizer=None,
        permission_engine=make_permission_engine(PermissionAction.ALLOW),
    )

    result, = await dispatcher.dispatch(running_state(), [make_call()])

    assert result.error is None
    assert result.content == "allowed"


@pytest.mark.asyncio
async def test_permission_engine_deny_prevents_handler_execution() -> None:
    handler_called = False

    async def handler(arguments):
        nonlocal handler_called
        handler_called = True
        return "must not execute"

    dispatcher = make_dispatcher(
        [make_tool()],
        {"filesystem.read_file": handler},
        authorizer=None,
        permission_engine=make_permission_engine(PermissionAction.DENY),
    )

    result, = await dispatcher.dispatch(running_state(), [make_call()])

    assert result.error is not None
    assert result.error.code == "permission_denied"
    assert result.error.message == "测试策略：deny"
    assert handler_called is False


@pytest.mark.asyncio
async def test_permission_engine_requires_approval_before_handler_execution() -> None:
    handler_called = False

    async def handler(arguments):
        nonlocal handler_called
        handler_called = True
        return "must wait"

    dispatcher = make_dispatcher(
        [make_tool()],
        {"filesystem.read_file": handler},
        authorizer=None,
        permission_engine=make_permission_engine(PermissionAction.REQUIRE_APPROVAL),
    )

    result, = await dispatcher.dispatch(running_state(), [make_call()])

    assert result.error is not None
    assert result.error.code == "approval_required"
    assert handler_called is False


@pytest.mark.asyncio
async def test_permission_engine_accepts_only_matching_approval_binding() -> None:
    async def handler(arguments):
        return "approved"

    state = running_state()
    call = make_call()
    engine = make_permission_engine(PermissionAction.REQUIRE_APPROVAL)
    dispatcher = make_dispatcher(
        [make_tool()],
        {"filesystem.read_file": handler},
        authorizer=None,
        permission_engine=engine,
    )
    decision = dispatcher.evaluate_permission(state, call)
    assert decision is not None
    assert decision.approval_binding is not None

    result, = await dispatcher.dispatch(
        state,
        [call],
        approved_permissions={call.id: decision.approval_binding},
    )

    assert result.error is None
    assert result.content == "approved"


@pytest.mark.asyncio
async def test_permission_engine_rejects_approval_binding_for_changed_arguments() -> None:
    handler_called = False

    async def handler(arguments):
        nonlocal handler_called
        handler_called = True
        return "must not execute"

    state = running_state()
    original_call = make_call(arguments={"path": "README.md"})
    changed_call = make_call(arguments={"path": "secrets.txt"})
    engine = make_permission_engine(PermissionAction.REQUIRE_APPROVAL)
    dispatcher = make_dispatcher(
        [make_tool()],
        {"filesystem.read_file": handler},
        authorizer=None,
        permission_engine=engine,
    )
    original_decision = dispatcher.evaluate_permission(state, original_call)
    assert original_decision is not None
    assert original_decision.approval_binding is not None

    result, = await dispatcher.dispatch(
        state,
        [changed_call],
        approved_permissions={changed_call.id: original_decision.approval_binding},
    )

    assert result.error is not None
    assert result.error.code == "approval_binding_mismatch"
    assert handler_called is False


@pytest.mark.asyncio
async def test_permission_engine_rejects_approval_binding_when_policy_allows() -> None:
    async def handler(arguments):
        return "must not use approval"

    state = running_state()
    call = make_call()
    engine = make_permission_engine(PermissionAction.ALLOW)
    dispatcher = make_dispatcher(
        [make_tool()],
        {"filesystem.read_file": handler},
        authorizer=None,
        permission_engine=engine,
    )
    require_engine = make_permission_engine(PermissionAction.REQUIRE_APPROVAL)
    binding = require_engine.evaluate(state, make_tool(), call).approval_binding
    assert binding is not None

    result, = await dispatcher.dispatch(
        state,
        [call],
        approved_permissions={call.id: binding},
    )

    assert result.error is not None
    assert result.error.code == "approval_binding_unexpected"


def test_dispatcher_exposes_permission_engine_for_runtime_coordination() -> None:
    engine = make_permission_engine(PermissionAction.ALLOW)
    dispatcher = make_dispatcher(
        [make_tool()],
        {},
        authorizer=None,
        permission_engine=engine,
    )

    assert dispatcher.permission_engine is engine
    decision = dispatcher.evaluate_permission(running_state(), make_call())
    assert decision is not None
    assert decision.action == PermissionAction.ALLOW


@pytest.mark.asyncio
async def test_dispatch_executes_handler_and_returns_correlated_result() -> None:
    async def handler(arguments):
        return f"已读取：{arguments['path']}"

    call = make_call()
    dispatcher = make_dispatcher(
        [make_tool()],
        {"filesystem.read_file": handler},
    )

    results = await dispatcher.dispatch(running_state(), [call])

    assert len(results) == 1
    assert results[0].tool_call_id == call.id
    assert results[0].name == call.name
    assert results[0].content == "已读取：README.md"
    assert results[0].error is None


@pytest.mark.asyncio
async def test_dispatch_persists_execution_boundary_before_calling_handler() -> None:
    order: list[str] = []

    async def handler(arguments):
        order.append("handler")
        return "done"

    def on_started(call):
        order.append(f"started:{call.id}")

    dispatcher = make_dispatcher(
        [make_tool()],
        {"filesystem.read_file": handler},
    )
    call = make_call()

    result = await dispatcher.dispatch(
        running_state(),
        [call],
        on_execution_started=on_started,
    )

    assert result[0].content == "done"
    assert order == [f"started:{call.id}", "handler"]


@pytest.mark.asyncio
async def test_dispatch_does_not_call_handler_if_execution_boundary_persistence_fails() -> None:
    handler_called = False

    async def handler(arguments):
        nonlocal handler_called
        handler_called = True
        return "must not execute"

    def fail_to_persist(call):
        raise RuntimeError("database unavailable")

    dispatcher = make_dispatcher(
        [make_tool()],
        {"filesystem.read_file": handler},
    )

    with pytest.raises(RuntimeError, match="database unavailable"):
        await dispatcher.dispatch(
            running_state(),
            [make_call()],
            on_execution_started=fail_to_persist,
        )

    assert handler_called is False


@pytest.mark.asyncio
async def test_dispatch_returns_empty_tuple_for_empty_batch() -> None:
    dispatcher = make_dispatcher([], {})

    assert await dispatcher.dispatch(running_state(), []) == ()


@pytest.mark.asyncio
async def test_dispatch_requires_running_state() -> None:
    dispatcher = make_dispatcher([], {})

    with pytest.raises(ValueError, match="running 状态"):
        await dispatcher.dispatch(make_state(), [make_call()])


@pytest.mark.asyncio
async def test_dispatch_rejects_non_tool_call_items() -> None:
    dispatcher = make_dispatcher([], {})

    with pytest.raises(TypeError, match="ToolCall"):
        await dispatcher.dispatch(running_state(), ["not-a-call"])  # type: ignore[list-item]


@pytest.mark.asyncio
async def test_dispatch_rejects_duplicate_call_ids_before_execution() -> None:
    started: list[str] = []

    async def handler(arguments):
        started.append("called")
        return "ok"

    call = make_call()
    dispatcher = make_dispatcher(
        [make_tool()],
        {"filesystem.read_file": handler},
    )

    with pytest.raises(ValueError, match="重复"):
        await dispatcher.dispatch(running_state(), [call, call])

    assert started == []


@pytest.mark.asyncio
async def test_dispatch_prechecks_entire_batch_budget_before_any_execution() -> None:
    started: list[str] = []

    async def handler(arguments):
        started.append("called")
        return "ok"

    state = running_state(tool_call_count=9)
    dispatcher = make_dispatcher(
        [make_tool()],
        {"filesystem.read_file": handler},
    )

    with pytest.raises(StopRequested):
        await dispatcher.dispatch(
            state,
            [make_call(), make_call(arguments={"path": "other.txt"})],
        )

    assert started == []


@pytest.mark.asyncio
async def test_dispatch_fails_closed_when_no_authorizer_is_configured() -> None:
    async def handler(arguments):
        return "must not execute"

    dispatcher = make_dispatcher(
        [make_tool()],
        {"filesystem.read_file": handler},
        authorizer=None,
    )

    result = (await dispatcher.dispatch(running_state(), [make_call()]))[0]

    assert result.error is not None
    assert result.error.code == "permission_denied"


@pytest.mark.asyncio
async def test_dispatch_rejects_call_when_authorizer_denies() -> None:
    started: list[str] = []

    async def handler(arguments):
        started.append("called")
        return "must not execute"

    dispatcher = make_dispatcher(
        [make_tool()],
        {"filesystem.read_file": handler},
        authorizer=lambda state, tool, call: False,
    )

    result = (await dispatcher.dispatch(running_state(), [make_call()]))[0]

    assert result.error is not None
    assert result.error.code == "permission_denied"
    assert started == []


@pytest.mark.asyncio
async def test_dispatch_fails_closed_when_authorizer_raises() -> None:
    async def handler(arguments):
        return "must not execute"

    def broken_authorizer(state, tool, call):
        raise RuntimeError("secret internal details")

    dispatcher = make_dispatcher(
        [make_tool()],
        {"filesystem.read_file": handler},
        authorizer=broken_authorizer,
    )

    result = (await dispatcher.dispatch(running_state(), [make_call()]))[0]

    assert result.error is not None
    assert result.error.code == "authorization_failed"
    assert "secret" not in result.error.message


@pytest.mark.asyncio
async def test_dispatch_returns_error_for_unregistered_tool() -> None:
    dispatcher = make_dispatcher([], {})

    result = (await dispatcher.dispatch(running_state(), [make_call("missing.tool")]))[0]

    assert result.error is not None
    assert result.error.code == "tool_not_found"


@pytest.mark.asyncio
async def test_dispatch_returns_error_when_registered_tool_has_no_handler() -> None:
    dispatcher = make_dispatcher([make_tool()], {})

    result = (await dispatcher.dispatch(running_state(), [make_call()]))[0]

    assert result.error is not None
    assert result.error.code == "tool_unavailable"


@pytest.mark.asyncio
async def test_dispatch_validates_required_and_typed_arguments() -> None:
    dispatcher = make_dispatcher(
        [make_tool()],
        {"filesystem.read_file": lambda arguments: None},
    )

    result = (
        await dispatcher.dispatch(
            running_state(),
            [make_call(arguments={"path": 123})],
        )
    )[0]

    assert result.error is not None
    assert result.error.code == "invalid_tool_arguments"


@pytest.mark.asyncio
async def test_dispatch_rejects_additional_arguments() -> None:
    dispatcher = make_dispatcher(
        [make_tool()],
        {"filesystem.read_file": lambda arguments: None},
    )

    result = (
        await dispatcher.dispatch(
            running_state(),
            [make_call(arguments={"path": "README.md", "unexpected": True})],
        )
    )[0]

    assert result.error is not None
    assert result.error.code == "invalid_tool_arguments"


@pytest.mark.asyncio
async def test_dispatch_rejects_invalid_json_schema() -> None:
    invalid_schema = make_tool(
        parameters={
            "type": "object",
            "properties": {"path": {"type": "not-a-json-schema-type"}},
        }
    )

    async def handler(arguments):
        return "must not execute"

    dispatcher = make_dispatcher(
        [invalid_schema],
        {"filesystem.read_file": handler},
    )

    result = (await dispatcher.dispatch(running_state(), [make_call()]))[0]

    assert result.error is not None
    assert result.error.code == "invalid_tool_schema"


@pytest.mark.asyncio
async def test_dispatch_rejects_remote_json_schema_references() -> None:
    remote_schema = make_tool(
        parameters={
            "type": "object",
            "properties": {
                "value": {"$ref": "https://example.com/schema.json"},
            },
        }
    )

    async def handler(arguments):
        return "must not execute"

    dispatcher = make_dispatcher(
        [remote_schema],
        {"filesystem.read_file": handler},
    )

    result = (
        await dispatcher.dispatch(
            running_state(),
            [make_call(arguments={"value": "anything"})],
        )
    )[0]

    assert result.error is not None
    assert result.error.code == "invalid_tool_schema"


@pytest.mark.asyncio
async def test_dispatch_supports_local_json_schema_definitions() -> None:
    tool = make_tool(
        parameters={
            "type": "object",
            "$defs": {"path": {"type": "string"}},
            "properties": {"path": {"$ref": "#/$defs/path"}},
            "required": ["path"],
            "additionalProperties": False,
        }
    )

    async def handler(arguments):
        return arguments["path"]

    dispatcher = make_dispatcher([tool], {tool.name: handler})

    result = (await dispatcher.dispatch(running_state(), [make_call()]))[0]

    assert result.content == "README.md"


@pytest.mark.asyncio
async def test_dispatch_times_out_slow_handler() -> None:
    async def handler(arguments):
        await asyncio.sleep(0.1)
        return "too late"

    dispatcher = make_dispatcher(
        [make_tool()],
        {"filesystem.read_file": handler},
        timeout=0.01,
    )

    result = (await dispatcher.dispatch(running_state(), [make_call()]))[0]

    assert result.error is not None
    assert result.error.code == "tool_timeout"


@pytest.mark.asyncio
async def test_dispatch_propagates_external_task_cancellation() -> None:
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def handler(arguments):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    dispatcher = make_dispatcher(
        [make_tool()],
        {"filesystem.read_file": handler},
        timeout=5,
    )
    task = asyncio.create_task(dispatcher.dispatch(running_state(), [make_call()]))

    await started.wait()
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task

    assert cancelled.is_set()


@pytest.mark.asyncio
async def test_dispatch_sanitizes_handler_exceptions() -> None:
    async def handler(arguments):
        raise RuntimeError("/home/user/private/token=secret")

    dispatcher = make_dispatcher(
        [make_tool()],
        {"filesystem.read_file": handler},
    )

    result = (await dispatcher.dispatch(running_state(), [make_call()]))[0]

    assert result.error is not None
    assert result.error.code == "tool_execution_failed"
    assert "secret" not in result.error.message
    assert "/home/user" not in result.error.message


@pytest.mark.asyncio
async def test_dispatch_rejects_non_text_handler_output() -> None:
    async def handler(arguments):
        return 123  # type: ignore[return-value]

    dispatcher = make_dispatcher(
        [make_tool()],
        {"filesystem.read_file": handler},
    )

    result = (await dispatcher.dispatch(running_state(), [make_call()]))[0]

    assert result.error is not None
    assert result.error.code == "invalid_tool_output"


@pytest.mark.asyncio
async def test_dispatch_enforces_utf8_output_byte_limit() -> None:
    async def handler(arguments):
        return "你好"

    state = running_state(
        budget=RunBudget(
            max_model_steps=5,
            max_runtime_seconds=60,
            max_tool_calls=10,
            max_concurrent_tools=2,
            max_tool_output_bytes=5,
        )
    )
    dispatcher = make_dispatcher(
        [make_tool()],
        {"filesystem.read_file": handler},
    )

    result = (await dispatcher.dispatch(state, [make_call()]))[0]

    assert result.error is not None
    assert result.error.code == "tool_output_too_large"


@pytest.mark.asyncio
async def test_dispatch_allows_output_at_exact_byte_limit() -> None:
    async def handler(arguments):
        return "你好"

    state = running_state(
        budget=RunBudget(
            max_model_steps=5,
            max_runtime_seconds=60,
            max_tool_calls=10,
            max_concurrent_tools=2,
            max_tool_output_bytes=6,
        )
    )
    dispatcher = make_dispatcher(
        [make_tool()],
        {"filesystem.read_file": handler},
    )

    result = (await dispatcher.dispatch(state, [make_call()]))[0]

    assert result.content == "你好"


@pytest.mark.asyncio
async def test_dispatch_rejects_invalid_tool_timeout_configuration() -> None:
    with pytest.raises(ValueError, match="有限的正数"):
        ToolDispatcher(ToolRegistry(), {}, tool_timeout_seconds=float("inf"))


@pytest.mark.asyncio
async def test_dispatch_injects_trusted_run_and_tool_call_context() -> None:
    observed = []
    tool = make_tool(
        "context.inspect",
        parameters={"type": "object"},
    )
    state = running_state()
    call = ToolCall(name=tool.name, arguments={})

    async def handler(arguments, context):
        observed.append(context)
        return f"{context.run_id}:{context.tool_call_id}:{context.tool_name}"

    dispatcher = ToolDispatcher(
        ToolRegistry((tool,)),
        {},
        contextual_handlers={tool.name: handler},
        authorizer=allow_all,
        stop_controller=fixed_stop_controller(),
    )

    result, = await dispatcher.dispatch(state, (call,))

    assert result.error is None
    assert result.content == f"{state.run_id}:{call.id}:{tool.name}"
    assert len(observed) == 1
    assert observed[0].run_id == state.run_id
    assert observed[0].tool_call_id == call.id
    assert observed[0].tool_name == tool.name


def test_dispatch_rejects_duplicate_normal_and_contextual_handlers() -> None:
    tool = make_tool("context.inspect", parameters={"type": "object"})

    async def handler(arguments):
        return "normal"

    async def contextual_handler(arguments, context):
        return "contextual"

    with pytest.raises(ValueError, match="不能同时"):
        ToolDispatcher(
            ToolRegistry((tool,)),
            {tool.name: handler},
            contextual_handlers={tool.name: contextual_handler},
            authorizer=allow_all,
        )


@pytest.mark.asyncio
async def test_dispatch_runs_read_only_tools_with_bounded_concurrency() -> None:
    active = 0
    maximum_active = 0
    lock = asyncio.Lock()

    async def handler(arguments):
        nonlocal active, maximum_active
        async with lock:
            active += 1
            maximum_active = max(maximum_active, active)
        await asyncio.sleep(0.02)
        async with lock:
            active -= 1
        return "ok"

    tools = [
        make_tool(f"read.tool_{index}", read_only=True, parameters={"type": "object"})
        for index in range(4)
    ]
    registry = ToolRegistry(tools)
    dispatcher = ToolDispatcher(
        registry,
        {tool.name: handler for tool in tools},
        authorizer=allow_all,
        stop_controller=fixed_stop_controller(),
        tool_timeout_seconds=1,
    )
    calls = [ToolCall(name=tool.name, arguments={}) for tool in tools]
    state = running_state(
        budget=RunBudget(
            max_model_steps=5,
            max_runtime_seconds=60,
            max_tool_calls=10,
            max_concurrent_tools=2,
            max_tool_output_bytes=1024,
        )
    )

    results = await dispatcher.dispatch(state, calls)

    assert maximum_active == 2
    assert len(results) == 4
    assert all(result.content == "ok" for result in results)


@pytest.mark.asyncio
async def test_dispatch_serializes_mutating_tools() -> None:
    active = 0
    maximum_active = 0

    async def handler(arguments):
        nonlocal active, maximum_active
        active += 1
        maximum_active = max(maximum_active, active)
        await asyncio.sleep(0.01)
        active -= 1
        return "ok"

    tools = [make_tool("write.one"), make_tool("write.two")]
    dispatcher = ToolDispatcher(
        ToolRegistry(tools),
        {tool.name: handler for tool in tools},
        authorizer=allow_all,
        stop_controller=fixed_stop_controller(),
    )
    calls = [ToolCall(name=tool.name, arguments={"path": "a"}) for tool in tools]

    await dispatcher.dispatch(running_state(), calls)

    assert maximum_active == 1


@pytest.mark.asyncio
async def test_dispatch_preserves_original_order_for_concurrent_read_only_calls() -> None:
    async def handler(arguments):
        await asyncio.sleep(arguments["delay"])
        return arguments["label"]

    schema = {
        "type": "object",
        "properties": {
            "delay": {"type": "number"},
            "label": {"type": "string"},
        },
        "required": ["delay", "label"],
    }
    tools = [
        make_tool("read.slow", read_only=True, parameters=schema),
        make_tool("read.fast", read_only=True, parameters=schema),
    ]
    dispatcher = make_dispatcher(
        tools,
        {tool.name: handler for tool in tools},
    )
    calls = [
        ToolCall(name="read.slow", arguments={"delay": 0.03, "label": "first"}),
        ToolCall(name="read.fast", arguments={"delay": 0.001, "label": "second"}),
    ]

    results = await dispatcher.dispatch(running_state(), calls)

    assert [result.content for result in results] == ["first", "second"]


@pytest.mark.asyncio
async def test_dispatch_passes_a_copy_of_arguments_to_handler() -> None:
    call = make_call()

    async def handler(arguments):
        arguments["path"] = "changed"
        return "ok"

    dispatcher = make_dispatcher(
        [make_tool()],
        {"filesystem.read_file": handler},
    )

    await dispatcher.dispatch(running_state(), [call])

    assert call.arguments["path"] == "README.md"


@pytest.mark.asyncio
async def test_dispatch_does_not_mutate_run_state() -> None:
    state = running_state(tool_call_count=2)
    before = state.model_dump(mode="python")

    async def handler(arguments):
        return "ok"

    dispatcher = make_dispatcher(
        [make_tool()],
        {"filesystem.read_file": handler},
    )

    await dispatcher.dispatch(state, [make_call()])

    assert state.model_dump(mode="python") == before
