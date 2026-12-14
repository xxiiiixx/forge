"""AgentRuntime 模型—工具闭环的确定性单元测试。"""

import asyncio
from collections import deque
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import pytest

from forge.events import RuntimeEventType
from forge.models import (
    FinishReason,
    Message,
    MessageRole,
    ModelResponse,
    RunBudget,
    RunState,
    RunStatus,
    TokenUsage,
    ToolCall,
)
from forge.persistence import (
    RunConflictError,
    SQLiteEventStore,
    SQLiteRuntimeStore,
    ToolApprovalConflictError,
    ToolApprovalStatus,
    ToolInvocationStatus,
)
from forge.runtime import AgentRuntime, ModelAdapterError, StopController
from forge.security.permissions import (
    PermissionAction,
    PermissionEngine,
    PermissionPolicy,
    PermissionRule,
)
from forge.security import (
    PermissionAction,
    PermissionEngine,
    PermissionPolicy,
    PermissionRule,
)
from forge.tools import ToolDefinition, ToolDispatcher, ToolRegistry

CREATED = datetime(2026, 12, 13, 10, 0, tzinfo=UTC)
NOW = CREATED + timedelta(seconds=2)
SESSION_ID = "00000000-0000-0000-0000-000000000001"


class ScriptedAdapter:
    """按预设顺序返回模型响应，并记录完整请求快照。"""

    def __init__(self, responses: list[Any]) -> None:
        self._responses = deque(responses)
        self.requests: list[tuple[tuple[Message, ...], tuple[dict[str, Any], ...]]] = []

    async def generate(self, *, messages, tools=()):
        self.requests.append(
            (
                tuple(messages),
                tuple({key: value for key, value in tool.items()} for tool in tools),
            )
        )
        if not self._responses:
            raise ModelAdapterError("没有剩余的预设响应")
        response = self._responses.popleft()
        if isinstance(response, BaseException):
            raise response
        return response


def make_budget(**overrides: Any) -> RunBudget:
    """创建覆盖模型、工具、并发和输出限制的测试预算。"""
    values: dict[str, Any] = {
        "max_model_steps": 5,
        "max_runtime_seconds": 60,
        "max_tool_calls": 10,
        "max_concurrent_tools": 2,
        "max_tool_output_bytes": 1024,
    }
    values.update(overrides)
    return RunBudget(**values)


def make_state(*, budget: RunBudget | None = None, **overrides: Any) -> RunState:
    """创建排队中的运行快照。"""
    values: dict[str, Any] = {
        "session_id": SESSION_ID,
        "budget": budget or make_budget(),
        "created_at": CREATED,
        "updated_at": CREATED,
    }
    values.update(overrides)
    return RunState.model_validate(values)


def user_message(content: str = "请执行任务") -> Message:
    """创建合法的任务输入消息。"""
    return Message(role=MessageRole.USER, content=content)


def assistant_response(
    content: str | None,
    *,
    finish_reason: FinishReason = FinishReason.END_TURN,
    tool_calls: tuple[ToolCall, ...] = (),
    usage: TokenUsage | None = None,
) -> ModelResponse:
    """构造符合 Forge 协议的模型响应。"""
    return ModelResponse(
        message=Message(
            role=MessageRole.ASSISTANT,
            content=content,
            tool_calls=tool_calls,
        ),
        finish_reason=finish_reason,
        usage=usage,
    )


def make_tool(
    name: str = "filesystem.read_file",
    *,
    replay_safe: bool = False,
    read_only: bool = True,
) -> ToolDefinition:
    """创建参数必须包含 path 的测试工具。"""
    return ToolDefinition(
        name=name,
        description="读取测试文件",
        parameters={
            "type": "object",
            "properties": {"path": {"type": "string"}},
            "required": ["path"],
            "additionalProperties": False,
        },
        read_only=read_only,
        replay_safe=replay_safe,
    )


def allow_all(state, tool, call) -> bool:
    """明确允许测试中的工具调用。"""
    return True


def build_runtime(
    responses: list[Any],
    *,
    tools: tuple[ToolDefinition, ...] = (),
    handlers: dict[str, Any] | None = None,
    authorizer=allow_all,
    controller: StopController | None = None,
    runtime_store: SQLiteRuntimeStore | None = None,
    permission_engine: PermissionEngine | None = None,
):
    """创建共享注册表与停止控制器的 AgentRuntime 测试装置。"""
    stop_controller = controller or StopController(clock=lambda: NOW)
    registry = ToolRegistry(tools)
    dispatcher = ToolDispatcher(
        registry,
        handlers or {},
        authorizer=authorizer,
        permission_engine=permission_engine,
        stop_controller=stop_controller,
    )
    adapter = ScriptedAdapter(responses)
    runtime = AgentRuntime(
        adapter,
        dispatcher,
        stop_controller=stop_controller,
        runtime_store=runtime_store,
        clock=lambda: NOW,
    )
    return runtime, adapter, dispatcher


@pytest.mark.asyncio
async def test_run_completes_after_final_answer_and_records_usage() -> None:
    runtime, adapter, _ = build_runtime(
        [
            assistant_response(
                "任务已完成",
                usage=TokenUsage(input_tokens=12, output_tokens=7),
            )
        ]
    )

    result = await runtime.run(make_state(), [user_message()])

    assert result.state.status == RunStatus.COMPLETED
    assert result.state.step_count == 1
    assert result.state.token_usage == TokenUsage(input_tokens=12, output_tokens=7)
    assert result.final_message.id == result.messages[-1].id
    assert result.final_message.content == "任务已完成"
    assert len(adapter.requests) == 1


@pytest.mark.asyncio
async def test_run_executes_tool_then_returns_to_model() -> None:
    call = ToolCall(name="filesystem.read_file", arguments={"path": "README.md"})
    invoked: list[str] = []

    async def read_file(arguments):
        invoked.append(arguments["path"])
        return "文件内容"

    runtime, adapter, _ = build_runtime(
        [
            assistant_response(
                None,
                finish_reason=FinishReason.TOOL_CALLS,
                tool_calls=(call,),
            ),
            assistant_response("我已读取文件并完成任务"),
        ],
        tools=(make_tool(),),
        handlers={"filesystem.read_file": read_file},
    )

    result = await runtime.run(make_state(), [user_message()])

    assert result.state.status == RunStatus.COMPLETED
    assert result.state.step_count == 2
    assert result.state.tool_call_count == 1
    assert result.state.tool_result_count == 1
    assert invoked == ["README.md"]
    assert [message.role for message in result.messages] == [
        MessageRole.USER,
        MessageRole.ASSISTANT,
        MessageRole.TOOL,
        MessageRole.ASSISTANT,
    ]
    assert result.messages[2].tool_call_id == call.id
    assert result.messages[2].content == "文件内容"
    assert len(adapter.requests) == 2
    assert adapter.requests[0][1][0]["name"] == "filesystem.read_file"
    assert adapter.requests[1][0][-1].role == MessageRole.TOOL


@pytest.mark.asyncio
async def test_run_passes_only_model_visible_tool_schema() -> None:
    runtime, adapter, _ = build_runtime(
        [assistant_response("完成")],
        tools=(make_tool(),),
    )

    await runtime.run(make_state(), [user_message()])

    schema = adapter.requests[0][1][0]
    assert set(schema) == {"name", "description", "parameters"}
    assert schema["parameters"]["type"] == "object"


@pytest.mark.asyncio
async def test_run_continues_after_tool_error_message() -> None:
    call = ToolCall(name="missing.tool", arguments={})
    runtime, _, _ = build_runtime(
        [
            assistant_response(
                None,
                finish_reason=FinishReason.TOOL_CALLS,
                tool_calls=(call,),
            ),
            assistant_response("工具不可用，但任务已妥善结束"),
        ]
    )

    result = await runtime.run(make_state(), [user_message()])

    tool_message = result.messages[2]
    assert tool_message.role == MessageRole.TOOL
    assert tool_message.is_error is True
    assert tool_message.tool_call_id == call.id
    assert "未注册" in tool_message.content
    assert result.state.tool_call_count == 1
    assert result.state.status == RunStatus.COMPLETED


@pytest.mark.asyncio
async def test_run_accumulates_usage_and_keeps_unknown_totals_unknown() -> None:
    runtime, _, _ = build_runtime(
        [
            assistant_response(
                None,
                finish_reason=FinishReason.TOOL_CALLS,
                tool_calls=(ToolCall(name="missing.tool", arguments={}),),
                usage=TokenUsage(input_tokens=3, output_tokens=4),
            ),
            assistant_response(
                "完成",
                usage=TokenUsage(input_tokens=5, output_tokens=None),
            ),
        ]
    )

    result = await runtime.run(make_state(), [user_message()])

    assert result.state.token_usage.input_tokens == 8
    assert result.state.token_usage.output_tokens is None


@pytest.mark.asyncio
async def test_run_fails_safely_when_model_adapter_raises() -> None:
    runtime, _, _ = build_runtime([ModelAdapterError("secret=provider-key")])

    result = await runtime.run(make_state(), [user_message()])

    assert result.state.status == RunStatus.FAILED
    assert result.state.failure.code == "model_error"
    assert "secret" not in result.state.failure.message
    assert result.final_message is None


@pytest.mark.asyncio
async def test_run_counts_model_adapter_failures_as_consumed_steps() -> None:
    runtime, _, _ = build_runtime([ModelAdapterError("provider unavailable")])

    result = await runtime.run(make_state(), [user_message()])

    assert result.state.status == RunStatus.FAILED
    assert result.state.step_count == 1
    assert result.state.token_usage.input_tokens is None
    assert result.state.token_usage.output_tokens is None


@pytest.mark.asyncio
async def test_run_fails_safely_on_unexpected_model_exception() -> None:
    runtime, _, _ = build_runtime([RuntimeError("/private/path/token=secret")])

    result = await runtime.run(make_state(), [user_message()])

    assert result.state.status == RunStatus.FAILED
    assert result.state.failure.code == "model_error"
    assert "secret" not in result.state.failure.message


@pytest.mark.asyncio
async def test_run_rejects_non_model_response_from_adapter() -> None:
    runtime, _, _ = build_runtime(["not a ModelResponse"])

    result = await runtime.run(make_state(), [user_message()])

    assert result.state.status == RunStatus.FAILED
    assert result.state.failure.code == "invalid_model_response"


@pytest.mark.asyncio
async def test_run_fails_when_final_answer_is_empty() -> None:
    runtime, _, _ = build_runtime([assistant_response("   ")])

    result = await runtime.run(make_state(), [user_message()])

    assert result.state.status == RunStatus.FAILED
    assert result.state.failure.code == "empty_model_response"
    assert result.final_message is None


@pytest.mark.parametrize(
    ("finish_reason", "expected_code"),
    [
        (FinishReason.MAX_TOKENS, "model_max_tokens"),
        (FinishReason.CONTENT_FILTER, "model_content_filtered"),
        (FinishReason.UNKNOWN, "model_finish_reason_unknown"),
    ],
)
@pytest.mark.asyncio
async def test_run_maps_non_success_finish_reasons(
    finish_reason: FinishReason,
    expected_code: str,
) -> None:
    runtime, _, _ = build_runtime(
        [assistant_response("部分响应", finish_reason=finish_reason)]
    )

    result = await runtime.run(make_state(), [user_message()])

    assert result.state.status == RunStatus.FAILED
    assert result.state.failure.code == expected_code


@pytest.mark.asyncio
async def test_run_counts_invalid_model_response_as_consumed_step() -> None:
    runtime, _, _ = build_runtime(["invalid"])

    result = await runtime.run(make_state(), [user_message()])

    assert result.state.status == RunStatus.FAILED
    assert result.state.failure.code == "invalid_model_response"
    assert result.state.step_count == 1


@pytest.mark.asyncio
async def test_run_stops_if_model_response_arrives_after_runtime_budget() -> None:
    clock_values = iter((NOW, NOW + timedelta(seconds=2)))
    controller = StopController(clock=lambda: next(clock_values))
    budget = make_budget(max_runtime_seconds=1)
    runtime, adapter, _ = build_runtime(
        [assistant_response("响应虽然返回，但已经超时")],
        controller=controller,
    )

    result = await runtime.run(make_state(budget=budget), [user_message()])

    assert result.state.status == RunStatus.FAILED
    assert result.state.failure.code == "budget_exceeded"
    assert result.state.step_count == 1
    assert adapter.requests


@pytest.mark.asyncio
async def test_run_stops_before_exceeding_model_step_budget() -> None:
    call = ToolCall(name="missing.tool", arguments={})
    budget = make_budget(max_model_steps=1)
    runtime, adapter, _ = build_runtime(
        [
            assistant_response(
                None,
                finish_reason=FinishReason.TOOL_CALLS,
                tool_calls=(call,),
            ),
            assistant_response("不应请求第二轮"),
        ]
    )

    result = await runtime.run(make_state(budget=budget), [user_message()])

    assert result.state.status == RunStatus.FAILED
    assert result.state.failure.code == "budget_exceeded"
    assert result.state.step_count == 1
    assert len(adapter.requests) == 1


@pytest.mark.asyncio
async def test_run_prechecks_entire_tool_batch_before_any_handler_starts() -> None:
    calls = (
        ToolCall(name="filesystem.read_file", arguments={"path": "one"}),
        ToolCall(name="filesystem.read_file", arguments={"path": "two"}),
    )
    invoked: list[str] = []

    async def read_file(arguments):
        invoked.append(arguments["path"])
        return "ok"

    budget = make_budget(max_tool_calls=1)
    runtime, _, _ = build_runtime(
        [
            assistant_response(
                None,
                finish_reason=FinishReason.TOOL_CALLS,
                tool_calls=calls,
            )
        ],
        tools=(make_tool(),),
        handlers={"filesystem.read_file": read_file},
    )

    result = await runtime.run(make_state(budget=budget), [user_message()])

    assert result.state.status == RunStatus.FAILED
    assert result.state.failure.code == "budget_exceeded"
    assert invoked == []
    assert result.state.tool_call_count == 0


@pytest.mark.asyncio
async def test_run_rejects_duplicate_tool_call_ids_without_execution() -> None:
    call = ToolCall(name="filesystem.read_file", arguments={"path": "README.md"})
    invoked: list[str] = []

    async def read_file(arguments):
        invoked.append(arguments["path"])
        return "ok"

    runtime, _, _ = build_runtime(
        [
            assistant_response(
                None,
                finish_reason=FinishReason.TOOL_CALLS,
                tool_calls=(call, call),
            )
        ],
        tools=(make_tool(),),
        handlers={"filesystem.read_file": read_file},
    )

    result = await runtime.run(make_state(), [user_message()])

    assert result.state.status == RunStatus.FAILED
    assert result.state.failure.code == "invalid_tool_calls"
    assert invoked == []


@pytest.mark.asyncio
async def test_run_stops_when_wall_clock_budget_is_exhausted() -> None:
    budget = make_budget(max_runtime_seconds=1)
    controller = StopController(clock=lambda: NOW)
    runtime, adapter, _ = build_runtime(
        [assistant_response("不应请求模型")],
        controller=controller,
    )
    state = make_state(budget=budget).transition(
        RunStatus.RUNNING,
        at=NOW - timedelta(seconds=1),
    )

    result = await runtime.run(state, [user_message()])

    assert result.state.status == RunStatus.FAILED
    assert result.state.failure.code == "budget_exceeded"
    assert adapter.requests == []


@pytest.mark.asyncio
async def test_run_accepts_an_already_running_state() -> None:
    runtime, _, _ = build_runtime([assistant_response("完成")])
    state = make_state().transition(RunStatus.RUNNING, at=NOW - timedelta(seconds=1))

    result = await runtime.run(state, [user_message()])

    assert result.state.status == RunStatus.COMPLETED
    assert result.state.started_at == state.started_at


@pytest.mark.asyncio
async def test_run_requires_latest_input_message_to_be_user() -> None:
    runtime, adapter, _ = build_runtime([assistant_response("不应执行")])
    messages = [
        Message(role=MessageRole.USER, content="任务"),
        Message(role=MessageRole.ASSISTANT, content="旧回答"),
    ]

    with pytest.raises(ValueError, match="user 消息"):
        await runtime.run(make_state(), messages)

    assert adapter.requests == []


@pytest.mark.asyncio
async def test_run_requires_at_least_one_message() -> None:
    runtime, adapter, _ = build_runtime([assistant_response("不应执行")])

    with pytest.raises(ValueError, match="至少需要一条"):
        await runtime.run(make_state(), [])

    assert adapter.requests == []


@pytest.mark.asyncio
async def test_run_rejects_non_message_items() -> None:
    runtime, adapter, _ = build_runtime([assistant_response("不应执行")])

    with pytest.raises(TypeError, match="Message"):
        await runtime.run(make_state(), [user_message(), "invalid"])  # type: ignore[list-item]

    assert adapter.requests == []


@pytest.mark.asyncio
async def test_run_rejects_non_runnable_state() -> None:
    runtime, adapter, _ = build_runtime([assistant_response("不应执行")])
    state = make_state().transition(RunStatus.RUNNING, at=NOW).transition(
        RunStatus.COMPLETED,
        at=NOW,
    )

    with pytest.raises(ValueError, match="queued 或 running"):
        await runtime.run(state, [user_message()])

    assert adapter.requests == []


@pytest.mark.asyncio
async def test_run_propagates_external_async_task_cancellation() -> None:
    started = asyncio.Event()

    class BlockingAdapter:
        async def generate(self, *, messages, tools=()):
            started.set()
            await asyncio.Event().wait()

    controller = StopController(clock=lambda: NOW)
    dispatcher = ToolDispatcher(
        ToolRegistry(),
        {},
        authorizer=allow_all,
        stop_controller=controller,
    )
    runtime = AgentRuntime(
        BlockingAdapter(),
        dispatcher,
        stop_controller=controller,
        clock=lambda: NOW,
    )
    task = asyncio.create_task(runtime.run(make_state(), [user_message()]))

    await started.wait()
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task


def test_runtime_requires_dispatcher_and_runtime_to_share_stop_controller() -> None:
    dispatcher = ToolDispatcher(ToolRegistry(), {}, stop_controller=StopController())

    with pytest.raises(ValueError, match="共享同一个 StopController"):
        AgentRuntime(
            ScriptedAdapter([]),
            dispatcher,
            stop_controller=StopController(),
        )


def test_run_state_records_model_usage_without_treating_unknown_as_zero() -> None:
    state = make_state().transition(RunStatus.RUNNING, at=NOW)
    first = state.record_model_step(TokenUsage(input_tokens=4, output_tokens=2), at=NOW)
    second = first.record_model_step(
        TokenUsage(input_tokens=3, output_tokens=None),
        at=NOW,
    )

    assert second.step_count == 2
    assert second.token_usage.input_tokens == 7
    assert second.token_usage.output_tokens is None


def test_run_state_records_positive_tool_call_batches() -> None:
    state = make_state().transition(RunStatus.RUNNING, at=NOW)
    updated = state.record_tool_calls(3, at=NOW)

    assert updated.tool_call_count == 3
    assert updated.revision == state.revision + 1


def test_run_state_rejects_invalid_tool_call_count() -> None:
    state = make_state().transition(RunStatus.RUNNING, at=NOW)

    with pytest.raises(ValueError, match="正整数"):
        state.record_tool_calls(0, at=NOW)


@pytest.fixture
def persistent_stores(tmp_path):
    """创建共享 SQLite EventStore 与 RuntimeStore，并在测试后关闭连接。"""
    event_store = SQLiteEventStore(tmp_path / "agent-runtime.db")
    runtime_store = SQLiteRuntimeStore(event_store)
    yield runtime_store, event_store
    event_store.close()


@pytest.mark.asyncio
async def test_persistent_run_saves_input_response_and_terminal_state(persistent_stores) -> None:
    runtime_store, event_store = persistent_stores
    runtime, adapter, _ = build_runtime(
        [assistant_response("持久化完成")],
        runtime_store=runtime_store,
    )
    state = make_state()
    incoming = user_message()

    result = await runtime.run(state, [incoming])

    stored_state = runtime_store.get_run(state.run_id)
    stored_messages = runtime_store.list_messages(state.session_id, run_id=state.run_id)
    events = event_store.list_events(state.run_id)

    assert result.state.status == RunStatus.COMPLETED
    assert stored_state == result.state
    assert [item.message for item in stored_messages] == [incoming, result.final_message]
    assert result.state.message_cursor == 2
    # RUN_STARTED 与最终回答分别各提交一次，模型响应和终态合并为一个 revision。
    assert result.state.revision == 2
    assert [event.type for event in events] == [
        RuntimeEventType.RUN_STARTED,
        RuntimeEventType.RUN_COMPLETED,
    ]
    assert events[0].state_revision == 1
    assert events[-1].state_revision == result.state.revision
    assert len(adapter.requests) == 1


@pytest.mark.asyncio
async def test_persistent_tool_cycle_saves_call_result_and_events(persistent_stores) -> None:
    runtime_store, event_store = persistent_stores
    call = ToolCall(name="filesystem.read_file", arguments={"path": "README.md"})

    async def read_file(arguments):
        return "已读取文件"

    runtime, _, _ = build_runtime(
        [
            assistant_response(None, finish_reason=FinishReason.TOOL_CALLS, tool_calls=(call,)),
            assistant_response("任务完成"),
        ],
        tools=(make_tool(replay_safe=True),),
        handlers={"filesystem.read_file": read_file},
        runtime_store=runtime_store,
    )
    state = make_state()
    incoming = user_message()

    result = await runtime.run(state, [incoming])

    stored = runtime_store.list_messages(state.session_id, run_id=state.run_id)
    events = event_store.list_events(state.run_id)

    assert result.state.status == RunStatus.COMPLETED
    assert result.state.tool_call_count == 1
    assert result.state.tool_result_count == 1
    assert [item.message.role for item in stored] == [
        MessageRole.USER,
        MessageRole.ASSISTANT,
        MessageRole.TOOL,
        MessageRole.ASSISTANT,
    ]
    assert stored[2].message.content == "已读取文件"
    assert [event.type for event in events] == [
        RuntimeEventType.RUN_STARTED,
        RuntimeEventType.TOOL_CALL_STARTED,
        RuntimeEventType.TOOL_CALL_COMPLETED,
        RuntimeEventType.RUN_COMPLETED,
    ]
    assert events[2].data.result_message_id == stored[2].message.id
    invocation = runtime_store.get_tool_invocation(state.run_id, call.id)
    assert invocation is not None
    assert invocation.status == ToolInvocationStatus.SUCCEEDED
    assert invocation.replay_safe is True
    assert invocation.result_message_id == stored[2].message.id
    assert runtime_store.get_run(state.run_id) == result.state


@pytest.mark.asyncio
async def test_persistent_model_failure_saves_failed_state_and_event(persistent_stores) -> None:
    runtime_store, event_store = persistent_stores
    runtime, _, _ = build_runtime(
        [ModelAdapterError("provider secret must not be persisted")],
        runtime_store=runtime_store,
    )
    state = make_state()

    result = await runtime.run(state, [user_message()])

    stored = runtime_store.get_run(state.run_id)
    events = event_store.list_events(state.run_id)

    assert result.state.status == RunStatus.FAILED
    assert stored == result.state
    assert stored.failure.code == "model_error"
    assert "secret" not in stored.failure.message
    assert [event.type for event in events] == [
        RuntimeEventType.RUN_STARTED,
        RuntimeEventType.RUN_FAILED,
    ]


@pytest.mark.asyncio
async def test_persistent_external_cancellation_marks_run_interrupted(persistent_stores) -> None:
    runtime_store, event_store = persistent_stores
    started = asyncio.Event()

    class BlockingAdapter:
        async def generate(self, *, messages, tools=()):
            started.set()
            await asyncio.Event().wait()

    controller = StopController(clock=lambda: NOW)
    dispatcher = ToolDispatcher(
        ToolRegistry(),
        {},
        authorizer=allow_all,
        stop_controller=controller,
    )
    runtime = AgentRuntime(
        BlockingAdapter(),
        dispatcher,
        stop_controller=controller,
        runtime_store=runtime_store,
        clock=lambda: NOW,
    )
    state = make_state()
    task = asyncio.create_task(runtime.run(state, [user_message()]))

    await started.wait()
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task

    stored = runtime_store.get_run(state.run_id)
    events = event_store.list_events(state.run_id)

    assert stored.status == RunStatus.INTERRUPTED
    assert [event.type for event in events] == [
        RuntimeEventType.RUN_STARTED,
        RuntimeEventType.RUN_INTERRUPTED,
    ]


@pytest.mark.asyncio
async def test_persistent_runtime_rejects_replaying_completed_queued_run(persistent_stores) -> None:
    runtime_store, _ = persistent_stores
    runtime, adapter, _ = build_runtime(
        [assistant_response("第一次执行")],
        runtime_store=runtime_store,
    )
    state = make_state()
    incoming = user_message()

    await runtime.run(state, [incoming])

    with pytest.raises(RunConflictError):
        await runtime.run(state, [incoming])

    assert len(adapter.requests) == 1


@pytest.mark.asyncio
async def test_persistent_runtime_rejects_running_state_until_recovery_exists(
    persistent_stores,
) -> None:
    runtime_store, _ = persistent_stores
    runtime, adapter, _ = build_runtime(
        [assistant_response("不应执行")],
        runtime_store=runtime_store,
    )
    running = make_state().transition(RunStatus.RUNNING, at=NOW)

    with pytest.raises(ValueError, match="只接受 queued"):
        await runtime.run(running, [user_message()])

    assert adapter.requests == []


@pytest.mark.asyncio
async def test_persistent_tool_error_saves_failed_tool_event(persistent_stores) -> None:
    runtime_store, event_store = persistent_stores
    call = ToolCall(name="missing.tool", arguments={})
    runtime, _, _ = build_runtime(
        [
            assistant_response(None, finish_reason=FinishReason.TOOL_CALLS, tool_calls=(call,)),
            assistant_response("我已处理工具错误"),
        ],
        runtime_store=runtime_store,
    )
    state = make_state()

    result = await runtime.run(state, [user_message()])
    stored = runtime_store.list_messages(state.session_id, run_id=state.run_id)
    events = event_store.list_events(state.run_id)

    assert result.state.status == RunStatus.COMPLETED
    assert stored[2].message.is_error is True
    assert result.state.tool_result_count == 1
    assert [event.type for event in events] == [
        RuntimeEventType.RUN_STARTED,
        RuntimeEventType.TOOL_CALL_FAILED,
        RuntimeEventType.RUN_COMPLETED,
    ]
    invocation = runtime_store.get_tool_invocation(state.run_id, call.id)
    assert invocation is not None
    assert invocation.status == ToolInvocationStatus.FAILED
    assert invocation.started_at is None
    assert events[1].data.error_code == "tool_not_found"


@pytest.mark.asyncio
async def test_persistent_cancellation_during_tool_keeps_ambiguous_invocation_executing(
    persistent_stores,
) -> None:
    runtime_store, event_store = persistent_stores
    call = ToolCall(name="filesystem.write_file", arguments={"path": "result.txt"})
    started = asyncio.Event()
    side_effects: list[str] = []

    async def write_file(arguments):
        side_effects.append("write_started")
        started.set()
        await asyncio.Event().wait()
        return "写入完成"

    runtime, _, _ = build_runtime(
        [
            assistant_response(
                None,
                finish_reason=FinishReason.TOOL_CALLS,
                tool_calls=(call,),
            ),
        ],
        tools=(make_tool("filesystem.write_file"),),
        handlers={"filesystem.write_file": write_file},
        runtime_store=runtime_store,
    )
    state = make_state()
    task = asyncio.create_task(runtime.run(state, [user_message()]))

    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    stored_state = runtime_store.get_run(state.run_id)
    invocation = runtime_store.get_tool_invocation(state.run_id, call.id)
    events = event_store.list_events(state.run_id)

    assert side_effects == ["write_started"]
    assert stored_state.status == RunStatus.INTERRUPTED
    assert stored_state.tool_call_count == 1
    assert stored_state.tool_result_count == 0
    assert invocation is not None
    assert invocation.status == ToolInvocationStatus.EXECUTING
    assert invocation.replay_safe is False
    assert invocation.result is None
    assert [event.type for event in events] == [
        RuntimeEventType.RUN_STARTED,
        RuntimeEventType.TOOL_CALL_STARTED,
        RuntimeEventType.RUN_INTERRUPTED,
    ]


@pytest.mark.asyncio
async def test_persistent_batch_commits_each_result_before_starting_next_tool(
    persistent_stores,
) -> None:
    runtime_store, event_store = persistent_stores
    first_call = ToolCall(
        name="filesystem.read_file",
        arguments={"path": "first.txt"},
    )
    second_call = ToolCall(
        name="filesystem.read_file",
        arguments={"path": "second.txt"},
    )
    second_started = asyncio.Event()
    calls_seen: list[str] = []

    async def read_file(arguments):
        path = arguments["path"]
        calls_seen.append(path)
        if path == "second.txt":
            second_started.set()
            await asyncio.Event().wait()
        return "first result"

    runtime, _, _ = build_runtime(
        [
            assistant_response(
                None,
                finish_reason=FinishReason.TOOL_CALLS,
                tool_calls=(first_call, second_call),
            ),
        ],
        tools=(make_tool(),),
        handlers={"filesystem.read_file": read_file},
        runtime_store=runtime_store,
    )
    state = make_state()
    task = asyncio.create_task(runtime.run(state, [user_message()]))

    await second_started.wait()
    first_invocation = runtime_store.get_tool_invocation(state.run_id, first_call.id)
    second_invocation = runtime_store.get_tool_invocation(state.run_id, second_call.id)
    stored_before_cancel = runtime_store.list_messages(
        state.session_id,
        run_id=state.run_id,
    )
    invocation_order = runtime_store.list_tool_invocations(state.run_id)
    assert [item.tool_call_id for item in invocation_order] == [
        first_call.id,
        second_call.id,
    ]
    assert [item.call_index for item in invocation_order] == [0, 1]
    assert first_invocation is not None
    assert first_invocation.status == ToolInvocationStatus.SUCCEEDED
    assert second_invocation is not None
    assert second_invocation.status == ToolInvocationStatus.EXECUTING

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    stored_state = runtime_store.get_run(state.run_id)
    events = event_store.list_events(state.run_id)
    first_invocation = runtime_store.get_tool_invocation(state.run_id, first_call.id)
    second_invocation = runtime_store.get_tool_invocation(state.run_id, second_call.id)

    assert first_invocation is not None
    assert second_invocation is not None
    assert calls_seen == ["first.txt", "second.txt"]
    assert stored_state.status == RunStatus.INTERRUPTED
    assert stored_state.tool_call_count == 2
    assert stored_state.tool_result_count == 1
    assert [item.message.role for item in stored_before_cancel] == [
        MessageRole.USER,
        MessageRole.ASSISTANT,
        MessageRole.TOOL,
    ]
    assert first_invocation.status == ToolInvocationStatus.SUCCEEDED
    assert first_invocation.result.content == "first result"
    assert second_invocation.status == ToolInvocationStatus.EXECUTING
    assert [event.type for event in events] == [
        RuntimeEventType.RUN_STARTED,
        RuntimeEventType.TOOL_CALL_STARTED,
        RuntimeEventType.TOOL_CALL_COMPLETED,
        RuntimeEventType.TOOL_CALL_STARTED,
        RuntimeEventType.RUN_INTERRUPTED,
    ]


def make_approval_engine(
    tool_name: str,
    *,
    version: int = 1,
    policy_id=None,
) -> PermissionEngine:
    """创建需要用户审批的确定性工具权限策略。"""
    policy_values = {
        "version": version,
        "rules": (
            PermissionRule(
                tool_name=tool_name,
                action=PermissionAction.REQUIRE_APPROVAL,
                reason="该工具调用需要用户审批",
            ),
        ),
    }
    if policy_id is not None:
        policy_values["policy_id"] = policy_id
    return PermissionEngine(PermissionPolicy(**policy_values))


@pytest.mark.asyncio
async def test_persistent_approval_pauses_before_execution_and_resumes_after_approval(
    persistent_stores,
) -> None:
    runtime_store, event_store = persistent_stores
    call = ToolCall(name="filesystem.write_file", arguments={"path": "result.txt"})
    written: list[str] = []

    async def write_file(arguments):
        written.append(arguments["path"])
        return "写入完成"

    runtime, adapter, _ = build_runtime(
        [
            assistant_response(None, finish_reason=FinishReason.TOOL_CALLS, tool_calls=(call,)),
            assistant_response("文件已安全写入"),
        ],
        tools=(make_tool("filesystem.write_file", read_only=False),),
        handlers={"filesystem.write_file": write_file},
        runtime_store=runtime_store,
        permission_engine=make_approval_engine("filesystem.write_file"),
    )
    state = make_state()

    waiting = await runtime.run(state, [user_message()])
    approval = runtime_store.get_tool_approval_for_call(state.run_id, call.id)
    events_before_approval = event_store.list_events(state.run_id)

    assert waiting.state.status == RunStatus.WAITING_FOR_APPROVAL
    assert waiting.state.pending_approvals == (call.id,)
    assert written == []
    assert len(adapter.requests) == 1
    assert approval is not None
    assert approval.status == ToolApprovalStatus.PENDING
    assert approval.consumed_at is None
    assert RuntimeEventType.TOOL_APPROVAL_REQUIRED in [
        event.type for event in events_before_approval
    ]
    assert RuntimeEventType.TOOL_CALL_STARTED not in [
        event.type for event in events_before_approval
    ]

    completed = await runtime.resolve_tool_approval(
        state.run_id,
        approval.approval_id,
        approved=True,
        reviewer_id="authenticated-user-1",
    )
    stored_approval = runtime_store.get_tool_approval(approval.approval_id)
    invocation = runtime_store.get_tool_invocation(state.run_id, call.id)
    events = event_store.list_events(state.run_id)

    assert completed.state.status == RunStatus.COMPLETED
    assert completed.final_message is not None
    assert written == ["result.txt"]
    assert len(adapter.requests) == 2
    assert stored_approval is not None
    assert stored_approval.status == ToolApprovalStatus.APPROVED
    assert stored_approval.reviewer_id == "authenticated-user-1"
    assert stored_approval.consumed_at is not None
    assert invocation is not None
    assert invocation.status == ToolInvocationStatus.SUCCEEDED
    assert [event.type for event in events] == [
        RuntimeEventType.RUN_STARTED,
        RuntimeEventType.TOOL_APPROVAL_REQUIRED,
        RuntimeEventType.TOOL_APPROVAL_RESOLVED,
        RuntimeEventType.RUN_STATUS_CHANGED,
        RuntimeEventType.TOOL_CALL_STARTED,
        RuntimeEventType.TOOL_CALL_COMPLETED,
        RuntimeEventType.RUN_COMPLETED,
    ]


@pytest.mark.asyncio
async def test_rejected_approval_returns_tool_error_without_running_handler(
    persistent_stores,
) -> None:
    runtime_store, event_store = persistent_stores
    call = ToolCall(name="filesystem.write_file", arguments={"path": "blocked.txt"})
    written: list[str] = []

    async def write_file(arguments):
        written.append(arguments["path"])
        return "不应执行"

    runtime, _, _ = build_runtime(
        [
            assistant_response(None, finish_reason=FinishReason.TOOL_CALLS, tool_calls=(call,)),
            assistant_response("用户拒绝了操作，我没有执行"),
        ],
        tools=(make_tool("filesystem.write_file", read_only=False),),
        handlers={"filesystem.write_file": write_file},
        runtime_store=runtime_store,
        permission_engine=make_approval_engine("filesystem.write_file"),
    )
    state = make_state()
    waiting = await runtime.run(state, [user_message()])
    approval = runtime_store.get_tool_approval_for_call(state.run_id, call.id)
    assert approval is not None

    completed = await runtime.resolve_tool_approval(
        state.run_id,
        approval.approval_id,
        approved=False,
        reviewer_id="authenticated-user-2",
    )
    stored_messages = runtime_store.list_messages(state.session_id, run_id=state.run_id)
    invocation = runtime_store.get_tool_invocation(state.run_id, call.id)
    stored_approval = runtime_store.get_tool_approval(approval.approval_id)

    assert waiting.state.status == RunStatus.WAITING_FOR_APPROVAL
    assert completed.state.status == RunStatus.COMPLETED
    assert written == []
    assert stored_messages[2].message.is_error is True
    assert "拒绝" in stored_messages[2].message.content
    assert invocation is not None
    assert invocation.status == ToolInvocationStatus.FAILED
    assert invocation.started_at is None
    assert stored_approval is not None
    assert stored_approval.status == ToolApprovalStatus.REJECTED
    assert stored_approval.consumed_at is None
    assert RuntimeEventType.TOOL_CALL_STARTED not in [
        event.type for event in event_store.list_events(state.run_id)
    ]


@pytest.mark.asyncio
async def test_multiple_approvals_hold_the_whole_batch_until_every_decision(
    persistent_stores,
) -> None:
    runtime_store, _ = persistent_stores
    calls = (
        ToolCall(name="filesystem.write_file", arguments={"path": "first.txt"}),
        ToolCall(name="filesystem.write_file", arguments={"path": "second.txt"}),
    )
    written: list[str] = []

    async def write_file(arguments):
        written.append(arguments["path"])
        return "写入完成"

    runtime, adapter, _ = build_runtime(
        [
            assistant_response(None, finish_reason=FinishReason.TOOL_CALLS, tool_calls=calls),
            assistant_response("批次已处理"),
        ],
        tools=(make_tool("filesystem.write_file", read_only=False),),
        handlers={"filesystem.write_file": write_file},
        runtime_store=runtime_store,
        permission_engine=make_approval_engine("filesystem.write_file"),
    )
    state = make_state()
    waiting = await runtime.run(state, [user_message()])
    approvals = runtime_store.list_tool_approvals(state.run_id)

    assert waiting.state.status == RunStatus.WAITING_FOR_APPROVAL
    assert waiting.state.pending_approvals == tuple(call.id for call in calls)
    assert len(approvals) == 2
    assert written == []
    assert len(adapter.requests) == 1

    first_result = await runtime.resolve_tool_approval(
        state.run_id,
        approvals[0].approval_id,
        approved=True,
        reviewer_id="authenticated-user-1",
    )
    assert first_result.state.status == RunStatus.WAITING_FOR_APPROVAL
    assert first_result.state.pending_approvals == (calls[1].id,)
    assert written == []
    assert len(adapter.requests) == 1

    # 对同一审批重复提交相同决定是幂等的，不会移除第二个待审批项。
    repeated = await runtime.resolve_tool_approval(
        state.run_id,
        approvals[0].approval_id,
        approved=True,
        reviewer_id="authenticated-user-1",
    )
    assert repeated.state == first_result.state
    assert written == []

    completed = await runtime.resolve_tool_approval(
        state.run_id,
        approvals[1].approval_id,
        approved=False,
        reviewer_id="authenticated-user-2",
    )
    assert completed.state.status == RunStatus.COMPLETED
    assert written == ["first.txt"]
    assert completed.state.tool_result_count == 2
    assert len(adapter.requests) == 2


@pytest.mark.asyncio
async def test_approval_resolution_rejects_changed_policy_snapshot(
    persistent_stores,
) -> None:
    runtime_store, _ = persistent_stores
    call = ToolCall(name="filesystem.write_file", arguments={"path": "result.txt"})
    policy_id = uuid4()
    first_engine = make_approval_engine(
        "filesystem.write_file",
        version=1,
        policy_id=policy_id,
    )
    runtime, _, _ = build_runtime(
        [assistant_response(None, finish_reason=FinishReason.TOOL_CALLS, tool_calls=(call,))],
        tools=(make_tool("filesystem.write_file", read_only=False),),
        handlers={"filesystem.write_file": lambda arguments: "写入"},
        runtime_store=runtime_store,
        permission_engine=first_engine,
    )
    state = make_state()
    waiting = await runtime.run(state, [user_message()])
    approval = runtime_store.get_tool_approval_for_call(state.run_id, call.id)
    assert approval is not None

    changed_runtime, _, _ = build_runtime(
        [],
        tools=(make_tool("filesystem.write_file", read_only=False),),
        runtime_store=runtime_store,
        permission_engine=make_approval_engine(
            "filesystem.write_file",
            version=2,
            policy_id=policy_id,
        ),
    )

    with pytest.raises(ToolApprovalConflictError, match="策略已变化"):
        await changed_runtime.resolve_tool_approval(
            state.run_id,
            approval.approval_id,
            approved=True,
            reviewer_id="authenticated-user-3",
        )

    stored_approval = runtime_store.get_tool_approval(approval.approval_id)
    stored_state = runtime_store.get_run(state.run_id)
    assert waiting.state.status == RunStatus.WAITING_FOR_APPROVAL
    assert stored_approval is not None
    assert stored_approval.status == ToolApprovalStatus.PENDING
    assert stored_state == waiting.state


def test_memory_runtime_rejects_policies_that_require_persistent_approval() -> None:
    with pytest.raises(ValueError, match="必须配置 SQLiteRuntimeStore"):
        build_runtime(
            [],
            tools=(make_tool("filesystem.write_file", read_only=False),),
            permission_engine=make_approval_engine("filesystem.write_file"),
        )


@pytest.mark.asyncio
async def test_resume_recovers_after_approval_commit_before_worker_claim(
    persistent_stores,
    monkeypatch,
) -> None:
    runtime_store, _ = persistent_stores
    call = ToolCall(name="filesystem.write_file", arguments={"path": "recover.txt"})
    written: list[str] = []

    async def write_file(arguments):
        written.append(arguments["path"])
        return "恢复写入"

    runtime, _, _ = build_runtime(
        [
            assistant_response(None, finish_reason=FinishReason.TOOL_CALLS, tool_calls=(call,)),
            assistant_response("恢复完成"),
        ],
        tools=(make_tool("filesystem.write_file", read_only=False),),
        handlers={"filesystem.write_file": write_file},
        runtime_store=runtime_store,
        permission_engine=make_approval_engine("filesystem.write_file"),
    )
    state = make_state()
    waiting = await runtime.run(state, [user_message()])
    approval = runtime_store.get_tool_approval_for_call(state.run_id, call.id)
    assert approval is not None
    original_run = runtime.run

    async def fail_before_claim(*args, **kwargs):
        raise RuntimeError("simulate process exit after approval commit")

    monkeypatch.setattr(runtime, "run", fail_before_claim)
    with pytest.raises(RuntimeError, match="simulate process exit"):
        await runtime.resolve_tool_approval(
            state.run_id,
            approval.approval_id,
            approved=True,
            reviewer_id="authenticated-user-4",
        )
    monkeypatch.setattr(runtime, "run", original_run)

    queued = runtime_store.get_run(state.run_id)
    assert queued is not None
    assert queued.status == RunStatus.QUEUED
    assert written == []

    resumed = await runtime.resume(state.run_id)

    assert resumed.state.status == RunStatus.COMPLETED
    assert written == ["recover.txt"]

def make_approval_engine(*tool_names: str) -> PermissionEngine:
    """为指定工具创建需要人工审批的确定性权限策略。"""
    return PermissionEngine(
        PermissionPolicy(
            rules=tuple(
                PermissionRule(
                    tool_name=name,
                    action=PermissionAction.REQUIRE_APPROVAL,
                    reason="该工具操作需要用户确认",
                )
                for name in tool_names
            )
        )
    )


@pytest.mark.asyncio
async def test_persistent_tool_approval_pauses_and_resumes_original_call(persistent_stores) -> None:
    runtime_store, event_store = persistent_stores
    call = ToolCall(name="filesystem.read_file", arguments={"path": "README.md"})
    invoked: list[str] = []

    async def read_file(arguments):
        invoked.append(arguments["path"])
        return "已读取文件"

    runtime, adapter, _ = build_runtime(
        [
            assistant_response(None, finish_reason=FinishReason.TOOL_CALLS, tool_calls=(call,)),
            assistant_response("任务完成"),
        ],
        tools=(make_tool(),),
        handlers={"filesystem.read_file": read_file},
        runtime_store=runtime_store,
        permission_engine=make_approval_engine("filesystem.read_file"),
    )
    state = make_state()
    waiting = await runtime.run(state, [user_message()])

    assert waiting.state.status == RunStatus.WAITING_FOR_APPROVAL
    assert waiting.state.pending_approvals == (call.id,)
    assert invoked == []
    assert len(adapter.requests) == 1
    stored_invocation = runtime_store.get_tool_invocation(state.run_id, call.id)
    assert stored_invocation is not None
    assert stored_invocation.status == ToolInvocationStatus.PREPARED
    approvals = runtime_store.list_tool_approvals(state.run_id)
    assert len(approvals) == 1
    approval = approvals[0]
    assert approval.status.value == "pending"
    assert approval.binding.tool_call_id == call.id
    assert [event.type for event in event_store.list_events(state.run_id)] == [
        RuntimeEventType.RUN_STARTED,
        RuntimeEventType.TOOL_APPROVAL_REQUIRED,
    ]

    resumed = await runtime.resolve_tool_approval(
        state.run_id,
        approval.approval_id,
        approved=True,
        reviewer_id="user:reviewer-1",
    )

    assert resumed.state.status == RunStatus.COMPLETED
    assert resumed.state.pending_approvals == ()
    assert resumed.state.tool_call_count == 1
    assert resumed.state.tool_result_count == 1
    assert invoked == ["README.md"]
    assert len(adapter.requests) == 2
    assert [message.role for message in resumed.messages] == [
        MessageRole.USER,
        MessageRole.ASSISTANT,
        MessageRole.TOOL,
        MessageRole.ASSISTANT,
    ]
    stored_approval = runtime_store.get_tool_approval(approval.approval_id)
    assert stored_approval is not None
    assert stored_approval.status.value == "approved"
    assert stored_approval.reviewer_id == "user:reviewer-1"
    assert stored_approval.consumed_at is not None
    stored_invocation = runtime_store.get_tool_invocation(state.run_id, call.id)
    assert stored_invocation is not None
    assert stored_invocation.status == ToolInvocationStatus.SUCCEEDED
    assert stored_invocation.started_at == stored_approval.consumed_at
    assert [event.type for event in event_store.list_events(state.run_id)] == [
        RuntimeEventType.RUN_STARTED,
        RuntimeEventType.TOOL_APPROVAL_REQUIRED,
        RuntimeEventType.TOOL_APPROVAL_RESOLVED,
        RuntimeEventType.RUN_STATUS_CHANGED,
        RuntimeEventType.TOOL_CALL_STARTED,
        RuntimeEventType.TOOL_CALL_COMPLETED,
        RuntimeEventType.RUN_COMPLETED,
    ]


@pytest.mark.asyncio
async def test_rejected_tool_approval_never_starts_handler(persistent_stores) -> None:
    runtime_store, event_store = persistent_stores
    call = ToolCall(name="filesystem.read_file", arguments={"path": "secrets.txt"})
    invoked: list[str] = []

    async def read_file(arguments):
        invoked.append(arguments["path"])
        return "不应执行"

    runtime, _, _ = build_runtime(
        [
            assistant_response(None, finish_reason=FinishReason.TOOL_CALLS, tool_calls=(call,)),
            assistant_response("我会尊重拒绝决定"),
        ],
        tools=(make_tool(),),
        handlers={"filesystem.read_file": read_file},
        runtime_store=runtime_store,
        permission_engine=make_approval_engine("filesystem.read_file"),
    )
    state = make_state()
    waiting = await runtime.run(state, [user_message()])
    approval = runtime_store.list_tool_approvals(state.run_id)[0]

    result = await runtime.resolve_tool_approval(
        state.run_id,
        approval.approval_id,
        approved=False,
        reviewer_id="user:reviewer-2",
    )

    assert result.state.status == RunStatus.COMPLETED
    assert invoked == []
    tool_message = next(message for message in result.messages if message.role == MessageRole.TOOL)
    assert tool_message.is_error is True
    assert tool_message.content == "用户拒绝了该工具调用"
    stored_approval = runtime_store.get_tool_approval(approval.approval_id)
    assert stored_approval is not None
    assert stored_approval.status.value == "rejected"
    assert stored_approval.consumed_at is None
    invocation = runtime_store.get_tool_invocation(state.run_id, call.id)
    assert invocation is not None
    assert invocation.status == ToolInvocationStatus.FAILED
    assert invocation.started_at is None
    event_types = [event.type for event in event_store.list_events(state.run_id)]
    assert RuntimeEventType.TOOL_CALL_STARTED not in event_types
    assert RuntimeEventType.TOOL_CALL_FAILED in event_types
    assert waiting.state.status == RunStatus.WAITING_FOR_APPROVAL


@pytest.mark.asyncio
async def test_multiple_approvals_wait_for_all_decisions_before_execution(persistent_stores) -> None:
    runtime_store, _ = persistent_stores
    calls = (
        ToolCall(name="filesystem.read_file", arguments={"path": "one.txt"}),
        ToolCall(name="filesystem.read_file", arguments={"path": "two.txt"}),
    )
    invoked: list[str] = []

    async def read_file(arguments):
        invoked.append(arguments["path"])
        return arguments["path"]

    runtime, _, _ = build_runtime(
        [
            assistant_response(None, finish_reason=FinishReason.TOOL_CALLS, tool_calls=calls),
            assistant_response("两个文件处理完毕"),
        ],
        tools=(make_tool(),),
        handlers={"filesystem.read_file": read_file},
        runtime_store=runtime_store,
        permission_engine=make_approval_engine("filesystem.read_file"),
    )
    state = make_state()
    waiting = await runtime.run(state, [user_message()])
    approvals = runtime_store.list_tool_approvals(state.run_id)
    assert waiting.state.status == RunStatus.WAITING_FOR_APPROVAL
    assert waiting.state.pending_approvals == tuple(call.id for call in calls)
    assert len(approvals) == 2

    first = await runtime.resolve_tool_approval(
        state.run_id,
        approvals[0].approval_id,
        approved=True,
        reviewer_id="user:reviewer-3",
    )
    assert first.state.status == RunStatus.WAITING_FOR_APPROVAL
    assert invoked == []

    duplicate = await runtime.resolve_tool_approval(
        state.run_id,
        approvals[0].approval_id,
        approved=True,
        reviewer_id="user:reviewer-3",
    )
    assert duplicate.state.status == RunStatus.WAITING_FOR_APPROVAL
    assert invoked == []

    completed = await runtime.resolve_tool_approval(
        state.run_id,
        approvals[1].approval_id,
        approved=True,
        reviewer_id="user:reviewer-3",
    )
    assert completed.state.status == RunStatus.COMPLETED
    assert invoked == ["one.txt", "two.txt"]
    assert completed.state.tool_result_count == 2
    assert all(
        item.status.value == "approved" and item.consumed_at is not None
        for item in runtime_store.list_tool_approvals(state.run_id)
    )

