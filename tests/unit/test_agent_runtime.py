"""AgentRuntime 模型—工具闭环的确定性单元测试。"""

import asyncio
from collections import deque
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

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
from forge.runtime import AgentRuntime, ModelAdapterError, StopController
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


def make_tool(name: str = "filesystem.read_file") -> ToolDefinition:
    """创建参数必须包含 path 的只读测试工具。"""
    return ToolDefinition(
        name=name,
        description="读取测试文件",
        parameters={
            "type": "object",
            "properties": {"path": {"type": "string"}},
            "required": ["path"],
            "additionalProperties": False,
        },
        read_only=True,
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
):
    """创建共享注册表与停止控制器的 AgentRuntime 测试装置。"""
    stop_controller = controller or StopController(clock=lambda: NOW)
    registry = ToolRegistry(tools)
    dispatcher = ToolDispatcher(
        registry,
        handlers or {},
        authorizer=authorizer,
        stop_controller=stop_controller,
    )
    adapter = ScriptedAdapter(responses)
    runtime = AgentRuntime(
        adapter,
        dispatcher,
        stop_controller=stop_controller,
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
