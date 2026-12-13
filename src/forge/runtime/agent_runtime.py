"""连接模型适配器、工具调度与运行预算的智能体执行循环。"""

import asyncio
from collections.abc import Callable, Sequence
from datetime import UTC, datetime

from pydantic import Field, model_validator

from forge.base import ImmutableModel
from forge.models import (
    FinishReason,
    Message,
    MessageRole,
    ModelResponse,
    RunFailure,
    RunState,
    RunStatus,
    ToolResult,
)
from forge.runtime.model_adapter import ModelAdapter, ModelAdapterError
from forge.runtime.stop_controller import StopController, StopReason, StopRequested
from forge.tools.dispatcher import ToolDispatcher
from forge.validation import normalize_utc_timestamp


class AgentRunResult(ImmutableModel):
    """一次 AgentRuntime 执行后的状态与完整内存消息记录。"""

    state: RunState = Field(description="本次执行结束时的运行状态快照")
    messages: tuple[Message, ...] = Field(
        description="包含输入、assistant 响应和工具结果的完整消息序列",
    )
    final_message: Message | None = Field(
        default=None,
        description="任务成功完成时的最终 assistant 消息",
    )

    @model_validator(mode="after")
    def validate_final_message(self) -> "AgentRunResult":
        """只有 completed 结果才能携带最终消息，且该消息必须属于记录。"""
        contains_final = self.final_message is not None and any(
            message.id == self.final_message.id for message in self.messages
        )
        if self.state.status == RunStatus.COMPLETED:
            if not contains_final:
                raise ValueError("completed 结果必须包含消息记录中的 final_message")
        elif self.final_message is not None:
            raise ValueError("非 completed 结果不能包含 final_message")
        return self


class AgentRuntime:
    """执行模型与工具交替的最小 Agent 循环。

    AgentRuntime 管理单次运行的内存消息序列和不可变 RunState 快照。它不负责
    会话消息持久化、RunState 仓储、事件 Outbox、用户审批、上下文压缩或流式输出；
    这些能力需要各自的仓储和服务接口，不能用内存状态假装已经持久化。

    模型请求与工具执行共用 ToolDispatcher 的 ToolRegistry 和 StopController，
    避免向模型公开的工具定义与实际执行的工具集合不一致。
    """

    def __init__(
        self,
        model_adapter: ModelAdapter,
        dispatcher: ToolDispatcher,
        *,
        stop_controller: StopController | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        if not callable(getattr(model_adapter, "generate", None)):
            raise TypeError("model_adapter 必须实现异步 generate 方法")
        if not isinstance(dispatcher, ToolDispatcher):
            raise TypeError("dispatcher 必须是 ToolDispatcher 实例")

        dispatcher_controller = dispatcher.stop_controller
        if stop_controller is not None and stop_controller is not dispatcher_controller:
            raise ValueError("AgentRuntime 与 ToolDispatcher 必须共享同一个 StopController")
        if clock is not None and not callable(clock):
            raise TypeError("clock 必须可调用")

        self._model_adapter = model_adapter
        self._dispatcher = dispatcher
        self._stop_controller = stop_controller or dispatcher_controller
        self._clock = clock or (lambda: datetime.now(UTC))

    async def run(
        self,
        state: RunState,
        messages: Sequence[Message],
    ) -> AgentRunResult:
        """从用户消息开始执行，直到最终回答或明确的失败状态。

        输入消息必须以 user 消息结束。queued 任务会在本方法中迁移为 running；
        已经 running 的任务可继续执行。其他生命周期状态必须交由专用协调器处理。
        """
        if not isinstance(state, RunState):
            raise TypeError("state 必须是 RunState 实例")

        transcript = list(messages)
        if not transcript:
            raise ValueError("运行至少需要一条输入消息")
        if any(not isinstance(message, Message) for message in transcript):
            raise TypeError("messages 中的每一项都必须是 Message")
        if transcript[-1].role != MessageRole.USER:
            raise ValueError("第一阶段的运行输入必须以 user 消息结束")

        if state.status == RunStatus.QUEUED:
            state = state.transition(RunStatus.RUNNING, at=self._now())
        elif state.status != RunStatus.RUNNING:
            raise ValueError("AgentRuntime 只接受 queued 或 running 状态的任务")

        final_message: Message | None = None

        while True:
            try:
                self._stop_controller.check_before_model_call(state)
            except StopRequested as error:
                state = self._finish_for_stop(state, error)
                break

            try:
                response = await self._model_adapter.generate(
                    messages=tuple(transcript),
                    tools=self._dispatcher.registry.schemas(),
                )
            except asyncio.CancelledError:
                # 外部取消必须传播给调用方，不能伪装成模型请求失败。
                raise
            except ModelAdapterError:
                state = state.record_model_step(None, at=self._now())
                state = self._fail(state, "model_error", "模型请求失败，请检查模型适配器配置")
                break
            except Exception:
                # 不把供应商异常原文写入运行状态，避免泄露密钥或请求细节。
                state = state.record_model_step(None, at=self._now())
                state = self._fail(state, "model_error", "模型请求发生未预期错误")
                break

            if not isinstance(response, ModelResponse):
                state = state.record_model_step(None, at=self._now())
                state = self._fail(state, "invalid_model_response", "模型适配器返回了无效响应")
                break

            state = state.record_model_step(response.usage, at=self._now())
            transcript.append(response.message)

            # 请求本身无法被预算检查强制中断；响应返回后立即再次检查墙钟时长。
            try:
                self._stop_controller.check_runtime(state)
            except StopRequested as error:
                state = self._finish_for_stop(state, error)
                break

            if response.finish_reason == FinishReason.END_TURN:
                if response.message.content is None or not response.message.content.strip():
                    state = self._fail(
                        state,
                        "empty_model_response",
                        "模型未返回有效的最终文本",
                    )
                else:
                    state = state.transition(RunStatus.COMPLETED, at=self._now())
                    final_message = response.message
                break

            if response.finish_reason == FinishReason.TOOL_CALLS:
                calls = response.message.tool_calls
                try:
                    results = await self._dispatcher.dispatch(state, calls)
                except asyncio.CancelledError:
                    raise
                except StopRequested as error:
                    state = self._finish_for_stop(state, error)
                    break
                except (TypeError, ValueError):
                    state = self._fail(
                        state,
                        "invalid_tool_calls",
                        "模型返回的工具调用无效，未执行该批操作",
                    )
                    break
                except Exception:
                    state = self._fail(
                        state,
                        "tool_dispatch_failed",
                        "工具调度发生未预期错误",
                    )
                    break

                # 调度器已处理整批调用；先记账，再检查返回结果关联是否完整。
                state = state.record_tool_calls(len(calls), at=self._now())
                if len(results) != len(calls) or any(
                    not isinstance(result, ToolResult)
                    or result.tool_call_id != call.id
                    or result.name != call.name
                    for call, result in zip(calls, results, strict=True)
                ):
                    state = self._fail(
                        state,
                        "tool_result_mismatch",
                        "工具调度结果与原始调用无法正确关联",
                    )
                    break

                transcript.extend(self._tool_message(result) for result in results)
                continue

            failure_details = {
                FinishReason.MAX_TOKENS: (
                    "model_max_tokens",
                    "模型响应达到输出长度上限，任务未能完成",
                ),
                FinishReason.CONTENT_FILTER: (
                    "model_content_filtered",
                    "模型响应被供应商内容过滤机制终止",
                ),
                FinishReason.UNKNOWN: (
                    "model_finish_reason_unknown",
                    "模型返回了无法识别的结束原因",
                ),
            }
            code, message = failure_details[response.finish_reason]
            state = self._fail(state, code, message)
            break

        return AgentRunResult(
            state=state,
            messages=tuple(transcript),
            final_message=final_message,
        )

    def _now(self) -> datetime:
        """读取注入时钟并规范化为 UTC。"""
        return normalize_utc_timestamp(self._clock(), "clock")

    def _fail(self, state: RunState, code: str, message: str) -> RunState:
        """将运行安全地收敛到包含脱敏错误摘要的 failed 终态。"""
        return state.transition(
            RunStatus.FAILED,
            at=self._now(),
            failure=RunFailure(code=code, message=message),
        )

    def _finish_for_stop(self, state: RunState, error: StopRequested) -> RunState:
        """将预算耗尽或取消检查转换为对应的运行状态快照。"""
        if error.reason == StopReason.CANCELLED:
            if state.status == RunStatus.RUNNING:
                state = state.transition(RunStatus.CANCELLING, at=self._now())
            if state.status == RunStatus.CANCELLING:
                return state.transition(RunStatus.CANCELLED, at=self._now())

        code = (
            "budget_exceeded"
            if error.reason == StopReason.BUDGET_EXHAUSTED
            else error.reason.value
        )
        return self._fail(state, code, str(error))

    @staticmethod
    def _tool_message(result: ToolResult) -> Message:
        """将工具结果映射为与 ToolCall ID 关联的标准 tool 消息。"""
        content = result.error.message if result.error is not None else result.content
        if content is None:
            raise ValueError("ToolResult 必须包含 content 或 error")
        return Message(
            role=MessageRole.TOOL,
            content=content,
            name=result.name,
            tool_call_id=result.tool_call_id,
            is_error=result.error is not None,
        )
