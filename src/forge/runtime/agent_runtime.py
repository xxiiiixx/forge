"""连接模型适配器、工具调度与持久化仓储的智能体执行循环。"""

import asyncio
import math
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from uuid import UUID, uuid4

from pydantic import Field, model_validator

from forge.base import ImmutableModel
from forge.events import (
    RunCancelledData,
    RunCompletedData,
    RunFailedData,
    RunInterruptedData,
    RunStartedData,
    RunStatusChangedData,
    RuntimeEventData,
    RuntimeEventType,
    ToolApprovalOutcome,
    ToolApprovalRequiredData,
    ToolApprovalResolvedData,
    ToolCallCompletedData,
    ToolCallFailedData,
    ToolCallStartedData,
)
from forge.models import (
    FinishReason,
    Message,
    MessageRole,
    ModelResponse,
    PermissionRequestBinding,
    RunFailure,
    RunState,
    RunStatus,
    ToolCall,
    ToolError,
    ToolResult,
)
from forge.persistence import (
    RunConflictError,
    RunLease,
    RunNotFoundError,
    RuntimeEventDraft,
    SQLiteRuntimeStore,
    ToolApprovalConflictError,
    ToolApprovalDraft,
    ToolApprovalResolutionDraft,
    ToolApprovalStatus,
    ToolInvocationDraft,
    ToolInvocationResultDraft,
    ToolInvocationStatus,
    WorkerLease,
    WorkerLeaseLostError,
)
from forge.runtime.model_adapter import ModelAdapter, ModelAdapterError
from forge.runtime.recovery_coordinator import RecoveryBlockedError, RecoveryCoordinator
from forge.runtime.recovery_planner import RecoveryActionKind, RecoveryIssue, RecoveryPlan
from forge.runtime.stop_controller import StopController, StopReason, StopRequested
from forge.security.permissions import PermissionAction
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
    """执行模型与工具交替的最小 Agent 循环，并消费经过校验的恢复计划。

    未配置 runtime_store 时，运行状态和消息仅保存在内存中。配置
    SQLiteRuntimeStore 后，运行开始、模型响应、工具结果和终态都会与事件
    在同一个 SQLite 事务中提交。新任务通过 run() 启动；已持久化中断任务
    必须通过 resume()，由 RecoveryCoordinator 校验后再恢复执行。

    持久化模式只把新运行最新的 user 消息作为新输入写入会话仓储。
    恢复模式则按 message_cursor 重建完整会话历史，不重复写入旧消息。
    """

    def __init__(
        self,
        model_adapter: ModelAdapter,
        dispatcher: ToolDispatcher,
        *,
        stop_controller: StopController | None = None,
        runtime_store: SQLiteRuntimeStore | None = None,
        clock: Callable[[], datetime] | None = None,
        worker_id: str | None = None,
        worker_lease_seconds: float = 30.0,
        heartbeat_interval_seconds: float | None = None,
    ) -> None:
        if not callable(getattr(model_adapter, "generate", None)):
            raise TypeError("model_adapter 必须实现异步 generate 方法")
        if not isinstance(dispatcher, ToolDispatcher):
            raise TypeError("dispatcher 必须是 ToolDispatcher 实例")

        dispatcher_controller = dispatcher.stop_controller
        if stop_controller is not None and stop_controller is not dispatcher_controller:
            raise ValueError("AgentRuntime 与 ToolDispatcher 必须共享同一个 StopController")
        if runtime_store is not None and not isinstance(runtime_store, SQLiteRuntimeStore):
            raise TypeError("runtime_store 必须是 SQLiteRuntimeStore 或 None")
        if clock is not None and not callable(clock):
            raise TypeError("clock 必须可调用")
        if isinstance(worker_lease_seconds, bool) or not isinstance(
            worker_lease_seconds, (int, float)
        ):
            raise TypeError("worker_lease_seconds 必须是数字")
        if not math.isfinite(worker_lease_seconds) or worker_lease_seconds <= 0:
            raise ValueError("worker_lease_seconds 必须大于 0")
        heartbeat_interval = (
            worker_lease_seconds / 3
            if heartbeat_interval_seconds is None
            else heartbeat_interval_seconds
        )
        if isinstance(heartbeat_interval, bool) or not isinstance(
            heartbeat_interval, (int, float)
        ):
            raise TypeError("heartbeat_interval_seconds 必须是数字")
        if (
            not math.isfinite(heartbeat_interval)
            or heartbeat_interval <= 0
            or heartbeat_interval >= worker_lease_seconds
        ):
            raise ValueError("heartbeat_interval_seconds 必须大于 0 且小于租约时长")
        if worker_id is not None and (
            not isinstance(worker_id, str)
            or not worker_id
            or worker_id != worker_id.strip()
            or len(worker_id) > 128
        ):
            raise ValueError("worker_id 必须是 1 到 128 个字符且不能包含首尾空白")

        permission_engine = dispatcher.permission_engine
        if runtime_store is None and permission_engine is not None and (
            permission_engine.policy.default_action == PermissionAction.REQUIRE_APPROVAL
            or any(
                rule.action == PermissionAction.REQUIRE_APPROVAL
                for rule in permission_engine.policy.rules
            )
        ):
            raise ValueError("require_approval 权限策略必须配置 SQLiteRuntimeStore")

        self._model_adapter = model_adapter
        self._dispatcher = dispatcher
        self._stop_controller = stop_controller or dispatcher_controller
        self._runtime_store = runtime_store
        self._clock = clock or (lambda: datetime.now(UTC))
        self._worker_id = worker_id or f"agent-{uuid4()}"
        self._worker_lease_seconds = float(worker_lease_seconds)
        self._heartbeat_interval_seconds = float(heartbeat_interval)
        self._worker_lease: WorkerLease | None = None
        self._run_leases: dict[UUID, RunLease] = {}

    async def run(
        self,
        state: RunState,
        messages: Sequence[Message],
        *,
        _recovery_plan: RecoveryPlan | None = None,
        _approval_resume: bool = False,
    ) -> AgentRunResult:
        """认领持久化任务并维持 Worker 心跳；内存模式直接执行。"""
        if not isinstance(_approval_resume, bool):
            raise TypeError("_approval_resume 必须是布尔值")
        if self._runtime_store is None:
            if _approval_resume:
                raise ValueError("审批恢复必须配置 SQLiteRuntimeStore")
            return await self._run_owned(
                state,
                messages,
                _recovery_plan=_recovery_plan,
            )

        if not isinstance(state, RunState):
            raise TypeError("state 必须是 RunState 实例")
        transcript = list(messages)
        if not transcript:
            raise ValueError("运行至少需要一条输入消息")
        if any(not isinstance(message, Message) for message in transcript):
            raise TypeError("messages 中的每一项都必须是 Message")
        if _approval_resume:
            if (
                _recovery_plan is not None
                or state.status != RunStatus.QUEUED
                or state.resume_count != 0
                or state.last_interrupted_at is not None
                or state.pending_approvals
                or transcript[-1].role != MessageRole.ASSISTANT
                or not transcript[-1].tool_calls
            ):
                raise RunConflictError("审批恢复必须引用已重新排队且包含原始工具调用的运行")
            stored_state = self._runtime_store.get_run(state.run_id)
            if (
                stored_state != state
                or transcript != self._load_session_history(state)
                or not self._approval_batch_ready(state, transcript)
            ):
                raise RunConflictError("审批恢复快照与已持久化审批账本不一致")
        elif _recovery_plan is None:
            if state.status != RunStatus.QUEUED:
                raise ValueError("持久化模式只接受 queued 新任务；恢复请使用 resume()")
            if transcript[-1].role != MessageRole.USER:
                raise ValueError("新运行的输入必须以 user 消息结束")
            self._runtime_store.create_run(state)

        worker_lease = self._ensure_worker_lease()
        run_lease = self._runtime_store.claim_run(
            state.run_id,
            self._worker_id,
            worker_lease.lease_token,
        )
        self._run_leases[state.run_id] = run_lease
        run_task = asyncio.current_task()
        if run_task is None:
            self._run_leases.pop(state.run_id, None)
            raise RuntimeError("AgentRuntime 必须在 asyncio Task 中运行")
        heartbeat_task = asyncio.create_task(
            self._heartbeat_worker(run_task, worker_lease, run_lease)
        )
        try:
            result = await self._run_owned(
                state,
                messages,
                _recovery_plan=_recovery_plan,
                _approval_resume=_approval_resume,
            )
        except BaseException:
            self._release_run_lease_if_stopped(state.run_id, run_lease.lease_token)
            raise
        else:
            if result.state.status != RunStatus.RUNNING:
                self._runtime_store.release_run_lease(
                    state.run_id,
                    run_lease.lease_token,
                )
            return result
        finally:
            heartbeat_task.cancel()
            try:
                await heartbeat_task
            except asyncio.CancelledError:
                pass
            self._run_leases.pop(state.run_id, None)

    def _ensure_worker_lease(self) -> WorkerLease:
        """取得有效 Worker 租约；只在旧租约已过期后才允许重新注册。"""
        if self._runtime_store is None:
            raise RuntimeError("Worker 租约需要 SQLiteRuntimeStore")
        if self._worker_lease is not None:
            try:
                self._worker_lease = self._runtime_store.heartbeat_worker(
                    self._worker_id,
                    self._worker_lease.lease_token,
                    lease_seconds=self._worker_lease_seconds,
                )
                return self._worker_lease
            except WorkerLeaseLostError:
                self._worker_lease = None
        self._worker_lease = self._runtime_store.register_worker(
            self._worker_id,
            lease_seconds=self._worker_lease_seconds,
        )
        return self._worker_lease

    async def _heartbeat_worker(
        self,
        run_task: asyncio.Task[object],
        worker_lease: WorkerLease,
        run_lease: RunLease,
    ) -> None:
        """持续续租；当前运行租约丢失时取消执行，避免失去所有权后继续写入。"""
        if self._runtime_store is None:
            return
        while True:
            await asyncio.sleep(self._heartbeat_interval_seconds)
            try:
                renewed = self._runtime_store.heartbeat_worker(
                    self._worker_id,
                    worker_lease.lease_token,
                    lease_seconds=self._worker_lease_seconds,
                    now=self._now(),
                    run_id=run_lease.run_id,
                    run_lease_token=run_lease.lease_token,
                )
                if (
                    self._worker_lease is not None
                    and self._worker_lease.lease_token == worker_lease.lease_token
                ):
                    self._worker_lease = renewed
            except Exception:
                run_task.cancel()
                return

    def _release_run_lease_if_stopped(self, run_id: UUID, lease_token: UUID) -> None:
        """只有任务已离开 running 状态时才释放租约。"""
        if self._runtime_store is None:
            return
        try:
            state = self._runtime_store.get_run(run_id)
            if state is not None and state.status != RunStatus.RUNNING:
                self._runtime_store.release_run_lease(
                    run_id,
                    lease_token,
                )
        except Exception:
            # 数据库不可用或租约已被回收时，保留现状并允许租约自然过期。
            return

    async def _run_owned(
        self,
        state: RunState,
        messages: Sequence[Message],
        *,
        _recovery_plan: RecoveryPlan | None = None,
        _approval_resume: bool = False,
    ) -> AgentRunResult:
        """执行新任务，或由内部恢复入口传入已验证的恢复计划。

        新任务输入必须以 user 消息结束。持久化新任务只接受 queued；
        恢复任务由 resume() 重建历史并提供匹配当前状态 revision 的计划。
        内存模式仍允许调用方传入已经 running 的状态。
        """
        if not isinstance(state, RunState):
            raise TypeError("state 必须是 RunState 实例")

        transcript = list(messages)
        if not transcript:
            raise ValueError("运行至少需要一条输入消息")
        if any(not isinstance(message, Message) for message in transcript):
            raise TypeError("messages 中的每一项都必须是 Message")
        if _approval_resume:
            if (
                self._runtime_store is None
                or state.status != RunStatus.QUEUED
                or state.resume_count != 0
                or state.last_interrupted_at is not None
                or state.pending_approvals
                or transcript[-1].role != MessageRole.ASSISTANT
                or not transcript[-1].tool_calls
            ):
                raise RunConflictError("审批恢复必须包含原始 assistant 工具调用")
        elif _recovery_plan is None:
            if transcript[-1].role != MessageRole.USER:
                raise ValueError("新运行的输入必须以 user 消息结束")
        else:
            if self._runtime_store is None:
                raise ValueError("恢复执行必须配置 SQLiteRuntimeStore")
            if (
                state.status != RunStatus.QUEUED
                or state.resume_count < 1
                or _recovery_plan.run_id != state.run_id
                or _recovery_plan.state_revision != state.revision
                or _recovery_plan.message_cursor != state.message_cursor
                or not _recovery_plan.can_resume
            ):
                raise RunConflictError("恢复计划与当前 queued 运行快照不一致")

        if self._runtime_store is not None:
            if _approval_resume:
                previous_state = state
                state = state.transition(RunStatus.RUNNING, at=self._now())
                resumed_event = self._event_draft(
                    state,
                    RuntimeEventType.RUN_STATUS_CHANGED,
                    RunStatusChangedData(
                        from_status=RunStatus.QUEUED,
                        to_status=RunStatus.RUNNING,
                        reason="全部审批已处理，恢复原始工具调用批次",
                    ),
                )
                state = self._commit_update(
                    previous_state,
                    state,
                    events=(resumed_event,),
                )
                state, transcript, approval_stopped = await self._execute_approved_tool_batch(
                    state,
                    transcript,
                )
                if approval_stopped:
                    return AgentRunResult(state=state, messages=tuple(transcript))
            elif _recovery_plan is None:
                if state.status != RunStatus.QUEUED:
                    raise ValueError("持久化模式只接受 queued 新任务；恢复请使用 resume()")
                self._runtime_store.create_run(state)
                previous_state = state
                state = state.transition(RunStatus.RUNNING, at=self._now())
                started_event = self._event_draft(
                    state,
                    RuntimeEventType.RUN_STARTED,
                    RunStartedData(started_at=state.started_at or self._now()),
                )
                state = self._commit_update(
                    previous_state,
                    state,
                    messages=(transcript[-1],),
                    events=(started_event,),
                )
            else:
                previous_state = state
                state = state.transition(RunStatus.RUNNING, at=self._now())
                resumed_event = self._event_draft(
                    state,
                    RuntimeEventType.RUN_STATUS_CHANGED,
                    RunStatusChangedData(
                        from_status=RunStatus.QUEUED,
                        to_status=RunStatus.RUNNING,
                        reason="恢复任务开始执行",
                    ),
                )
                state = self._commit_update(
                    previous_state,
                    state,
                    events=(resumed_event,),
                )
                state, transcript, recovery_stopped = await self._execute_recovery_actions(
                    state,
                    transcript,
                    _recovery_plan,
                )
                if recovery_stopped:
                    return AgentRunResult(state=state, messages=tuple(transcript))
        elif _recovery_plan is not None:
            raise ValueError("内存模式不支持持久化任务恢复")
        elif state.status == RunStatus.QUEUED:
            state = state.transition(RunStatus.RUNNING, at=self._now())
        elif state.status != RunStatus.RUNNING:
            raise ValueError("AgentRuntime 只接受 queued 或 running 状态的任务")

        final_message: Message | None = None

        while True:
            try:
                self._stop_controller.check_before_model_call(state)
            except StopRequested as error:
                state = self._finish_for_stop_persisted(state, error)
                break

            try:
                response = await self._model_adapter.generate(
                    messages=tuple(transcript),
                    tools=self._dispatcher.registry.schemas(),
                )
            except asyncio.CancelledError as error:
                self._persist_interrupted(state, error)
                raise
            except ModelAdapterError:
                previous_state = state
                state = state.record_model_step(None, at=self._now())
                state = self._commit_update(previous_state, state)
                previous_state = state
                state = self._fail(
                    state,
                    "model_error",
                    "模型请求失败，请检查模型适配器配置",
                )
                state = self._commit_failure(previous_state, state)
                break
            except Exception:
                # 不把供应商异常原文写入运行状态，避免泄露密钥或请求细节。
                previous_state = state
                state = state.record_model_step(None, at=self._now())
                state = self._commit_update(previous_state, state)
                previous_state = state
                state = self._fail(state, "model_error", "模型请求发生未预期错误")
                state = self._commit_failure(previous_state, state)
                break

            if not isinstance(response, ModelResponse):
                previous_state = state
                state = state.record_model_step(None, at=self._now())
                state = self._commit_update(previous_state, state)
                previous_state = state
                state = self._fail(
                    state,
                    "invalid_model_response",
                    "模型适配器返回了无效响应",
                )
                state = self._commit_failure(previous_state, state)
                break

            # 响应已经返回，即使此时预算耗尽，也必须先记录模型用量和原始消息。
            response_stop: StopRequested | None = None
            try:
                self._stop_controller.check_runtime(state)
            except StopRequested as error:
                response_stop = error

            invalid_tool_calls = False
            tool_stop: StopRequested | None = None
            if response.finish_reason == FinishReason.TOOL_CALLS and response_stop is None:
                calls = response.message.tool_calls
                call_ids = [call.id for call in calls]
                if len(call_ids) != len(set(call_ids)):
                    invalid_tool_calls = True
                else:
                    try:
                        self._stop_controller.check_before_tool_call(
                            state,
                            requested_count=len(calls),
                        )
                    except StopRequested as error:
                        tool_stop = error

            previous_state = state
            reserve_tool_calls = (
                len(response.message.tool_calls)
                if (
                    response.finish_reason == FinishReason.TOOL_CALLS
                    and response_stop is None
                    and tool_stop is None
                    and not invalid_tool_calls
                )
                else 0
            )
            state = state.record_model_step(
                response.usage,
                tool_call_count=reserve_tool_calls,
                at=self._now(),
            )
            transcript.append(response.message)

            invocation_drafts: tuple[ToolInvocationDraft, ...] = ()
            if self._runtime_store is not None and reserve_tool_calls:
                prepared: list[ToolInvocationDraft] = []
                for call_index, call in enumerate(response.message.tool_calls):
                    try:
                        replay_safe = self._dispatcher.registry.get(call.name).replay_safe
                    except LookupError:
                        replay_safe = False
                    prepared.append(
                        ToolInvocationDraft.from_call(
                            call,
                            assistant_message_id=response.message.id,
                            call_index=call_index,
                            replay_safe=replay_safe,
                            created_at=self._now(),
                        )
                    )
                invocation_drafts = tuple(prepared)

            # 最终回答必须与 completed 状态及 RUN_COMPLETED 事件在同一事务提交。
            # 否则进程可能在消息落库后、终态提交前崩溃，恢复时重复请求模型。
            if response.finish_reason == FinishReason.END_TURN and response_stop is None:
                if response.message.content is None or not response.message.content.strip():
                    failed = self._fail(
                        state,
                        "empty_model_response",
                        "模型未返回有效的最终文本",
                    )
                    # 模型响应与失败终态合并为一次持久化更新，只递增一个 revision。
                    failed = RunState.model_validate(
                        failed.model_dump(mode="python")
                        | {"revision": previous_state.revision + 1}
                    )
                    state = self._commit_failure(
                        previous_state,
                        failed,
                        messages=(response.message,),
                    )
                else:
                    completed = state.transition(RunStatus.COMPLETED, at=self._now())
                    # record_model_step 与终态迁移在内存中是两步，但数据库只提交一次。
                    completed = RunState.model_validate(
                        completed.model_dump(mode="python")
                        | {"revision": previous_state.revision + 1}
                    )
                    completed_events: tuple[RuntimeEventDraft, ...] = ()
                    if self._runtime_store is not None:
                        completed_events = (
                            self._event_draft(
                                completed,
                                RuntimeEventType.RUN_COMPLETED,
                                RunCompletedData(final_message_id=response.message.id),
                            ),
                        )
                    state = self._commit_update(
                        previous_state,
                        completed,
                        messages=(response.message,),
                        events=completed_events,
                    )
                    final_message = response.message
                break

            state = self._commit_update(
                previous_state,
                state,
                messages=(response.message,),
                tool_invocations=invocation_drafts,
            )

            if response_stop is not None:
                state = self._finish_for_stop_persisted(state, response_stop)
                break

            if response.finish_reason == FinishReason.TOOL_CALLS:
                if invalid_tool_calls:
                    previous_state = state
                    state = self._fail(
                        state,
                        "invalid_tool_calls",
                        "模型返回的工具调用无效，未执行该批操作",
                    )
                    state = self._commit_failure(previous_state, state)
                    break

                if tool_stop is not None:
                    state = self._finish_for_stop_persisted(state, tool_stop)
                    break

                calls = response.message.tool_calls

                if self._runtime_store is not None:
                    waiting_state = self._create_tool_approval_requests(state, calls)
                    if waiting_state is not None:
                        return AgentRunResult(
                            state=waiting_state,
                            messages=tuple(transcript),
                        )

                execution_failed = False
                if self._runtime_store is None:
                    # 内存模式保留只读工具并发；没有进程恢复账本需要逐个提交。
                    try:
                        self._stop_controller.check_runtime(state)
                        results = await self._dispatcher.dispatch(
                            state,
                            calls,
                            budget_prechecked=True,
                        )
                    except asyncio.CancelledError as error:
                        self._persist_interrupted(state, error)
                        raise
                    except StopRequested as error:
                        state = self._finish_for_stop_persisted(state, error)
                        execution_failed = True
                    except (TypeError, ValueError):
                        previous_state = state
                        state = self._fail(
                            state,
                            "invalid_tool_calls",
                            "模型返回的工具调用无效，未执行该批操作",
                        )
                        state = self._commit_failure(previous_state, state)
                        execution_failed = True
                    except Exception:
                        previous_state = state
                        state = self._fail(
                            state,
                            "tool_dispatch_failed",
                            "工具调度发生未预期错误",
                        )
                        state = self._commit_failure(previous_state, state)
                        execution_failed = True

                    if not execution_failed:
                        if len(results) != len(calls) or any(
                            not isinstance(result, ToolResult)
                            or result.tool_call_id != call.id
                            or result.name != call.name
                            for call, result in zip(calls, results, strict=True)
                        ):
                            previous_state = state
                            state = self._fail(
                                state,
                                "tool_result_mismatch",
                                "工具调度结果与原始调用无法正确关联",
                            )
                            state = self._commit_failure(previous_state, state)
                            execution_failed = True
                        else:
                            state = state.record_tool_results(len(calls), at=self._now())
                            tool_messages = tuple(
                                self._tool_message(result) for result in results
                            )
                            transcript.extend(tool_messages)
                else:
                    # 持久化模式逐个执行并提交结果，避免批次前半部分已产生副作用、
                    # 后半部分崩溃时，前半部分的已知结果仍被误标为未知。
                    for call in calls:
                        def mark_execution_started(
                            started_call: ToolCall,
                            *,
                            state_snapshot: RunState = state,
                        ) -> None:
                            """在处理函数启动前原子记录执行边界和生命周期事件。"""
                            if self._runtime_store is None:
                                return
                            started_event = self._event_draft(
                                state_snapshot,
                                RuntimeEventType.TOOL_CALL_STARTED,
                                ToolCallStartedData(
                                    tool_call_id=started_call.id,
                                    name=started_call.name,
                                ),
                            )
                            self._runtime_store.mark_tool_invocation_started(
                                state_snapshot.run_id,
                                started_call.id,
                                event=started_event,
                                at=started_event.created_at,
                                lease_token=self._run_leases[state_snapshot.run_id].lease_token,
                                        )

                        try:
                            self._stop_controller.check_runtime(state)
                            call_results = await self._dispatcher.dispatch(
                                state,
                                (call,),
                                on_execution_started=mark_execution_started,
                                budget_prechecked=True,
                            )
                        except asyncio.CancelledError as error:
                            self._persist_interrupted(state, error)
                            raise
                        except StopRequested as error:
                            state = self._finish_for_stop_persisted(state, error)
                            execution_failed = True
                            break
                        except (TypeError, ValueError):
                            previous_state = state
                            state = self._fail(
                                state,
                                "invalid_tool_calls",
                                "模型返回的工具调用无效，未执行该批操作",
                            )
                            state = self._commit_failure(previous_state, state)
                            execution_failed = True
                            break
                        except Exception:
                            previous_state = state
                            state = self._fail(
                                state,
                                "tool_dispatch_failed",
                                "工具调度发生未预期错误",
                            )
                            state = self._commit_failure(previous_state, state)
                            execution_failed = True
                            break

                        if (
                            len(call_results) != 1
                            or not isinstance(call_results[0], ToolResult)
                            or call_results[0].tool_call_id != call.id
                            or call_results[0].name != call.name
                        ):
                            previous_state = state
                            state = self._fail(
                                state,
                                "tool_result_mismatch",
                                "工具调度结果与原始调用无法正确关联",
                            )
                            state = self._commit_failure(previous_state, state)
                            execution_failed = True
                            break

                        result = call_results[0]
                        previous_state = state
                        state = state.record_tool_results(1, at=self._now())
                        tool_message = self._tool_message(result)
                        if result.error is None:
                            result_event = self._event_draft(
                                state,
                                RuntimeEventType.TOOL_CALL_COMPLETED,
                                ToolCallCompletedData(
                                    tool_call_id=call.id,
                                    result_message_id=tool_message.id,
                                    name=call.name,
                                ),
                            )
                        else:
                            result_event = self._event_draft(
                                state,
                                RuntimeEventType.TOOL_CALL_FAILED,
                                ToolCallFailedData(
                                    tool_call_id=call.id,
                                    name=call.name,
                                    error_code=result.error.code,
                                    message=result.error.message,
                                ),
                            )
                        result_draft = ToolInvocationResultDraft(
                            tool_call_id=call.id,
                            result_message_id=tool_message.id,
                            result=result,
                            finished_at=self._now(),
                        )
                        # 如果这笔事务失败，异常直接向上传播；不得把结果当成已保存。
                        state = self._commit_update(
                            previous_state,
                            state,
                            messages=(tool_message,),
                            events=(result_event,),
                            tool_invocation_results=(result_draft,),
                        )
                        transcript.append(tool_message)

                if execution_failed:
                    break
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
            previous_state = state
            state = self._fail(state, code, message)
            state = self._commit_failure(previous_state, state)
            break

        return AgentRunResult(
            state=state,
            messages=tuple(transcript),
            final_message=final_message,
        )


    async def resolve_tool_approval(
        self,
        run_id: UUID,
        approval_id: UUID,
        *,
        approved: bool,
        reviewer_id: str,
    ) -> AgentRunResult:
        """记录一次已认证用户的审批决定，并在全部审批完成后恢复原工具批次。

        reviewer_id 必须来自宿主 API 已认证的用户身份，不能直接信任模型或客户端
        自行声明的身份。重复提交相同决策是幂等的；不同决策会被拒绝。
        """
        if self._runtime_store is None:
            raise ValueError("工具审批必须配置 SQLiteRuntimeStore")
        if not isinstance(run_id, UUID) or not isinstance(approval_id, UUID):
            raise TypeError("run_id 和 approval_id 必须是 UUID")
        if not isinstance(approved, bool):
            raise TypeError("approved 必须是布尔值")

        state = self._runtime_store.get_run(run_id)
        if state is None:
            raise RunNotFoundError(f"run_id={run_id} 不存在")
        approval = self._runtime_store.get_tool_approval(approval_id)
        if approval is None or approval.binding.run_id != run_id:
            raise ToolApprovalConflictError("审批请求不存在或不属于当前运行")

        outcome = (
            ToolApprovalOutcome.APPROVED if approved else ToolApprovalOutcome.REJECTED
        )
        expected_status = (
            ToolApprovalStatus.APPROVED if approved else ToolApprovalStatus.REJECTED
        )
        if approval.status != ToolApprovalStatus.PENDING:
            if approval.status != expected_status:
                raise ToolApprovalConflictError("审批请求已经以相反决策处理")
            if state.status == RunStatus.WAITING_FOR_APPROVAL:
                return AgentRunResult(
                    state=state,
                    messages=tuple(self._load_session_history(state)),
                )
            if state.status == RunStatus.QUEUED:
                if state.resume_count > 0 or state.last_interrupted_at is not None:
                    return await self.resume(run_id)
                transcript = self._load_session_history(state)
                return await self.run(state, transcript, _approval_resume=True)
            raise ToolApprovalConflictError("审批请求已处理，当前运行不再等待审批")

        if (
            state.status != RunStatus.WAITING_FOR_APPROVAL
            or approval.binding.tool_call_id not in state.pending_approvals
        ):
            raise ToolApprovalConflictError("审批请求不属于当前运行的待审批集合")

        transcript = self._load_session_history(state)
        call = next(
            (
                call
                for message in transcript
                if message.role == MessageRole.ASSISTANT
                for call in message.tool_calls
                if call.id == approval.binding.tool_call_id
            ),
            None,
        )
        if call is None:
            raise ToolApprovalConflictError("审批请求引用的原始 assistant 工具调用不存在")

        decision = self._dispatcher.evaluate_permission(state, call)
        if (
            decision is None
            or decision.action != PermissionAction.REQUIRE_APPROVAL
            or decision.approval_binding != approval.binding
        ):
            raise ToolApprovalConflictError("权限策略已变化，原审批请求绑定已失效")

        resolution = ToolApprovalResolutionDraft(
            approval_id=approval_id,
            outcome=outcome,
            reviewer_id=reviewer_id,
            resolved_at=self._now(),
        )
        next_state = state.resolve_approval(
            approval.binding.tool_call_id,
            at=resolution.resolved_at,
        )
        event = RuntimeEventDraft(
            run_id=run_id,
            session_id=state.session_id,
            type=RuntimeEventType.TOOL_APPROVAL_RESOLVED,
            created_at=resolution.resolved_at,
            state_revision=next_state.revision,
            data=ToolApprovalResolvedData(
                approval_id=approval_id,
                tool_call_id=approval.binding.tool_call_id,
                outcome=outcome,
                reviewer_id=resolution.reviewer_id,
                policy_id=approval.binding.policy_id,
                policy_version=approval.binding.policy_version,
            ),
        )
        next_state = self._commit_update(
            state,
            next_state,
            events=(event,),
            tool_approval_resolutions=(resolution,),
        )
        if next_state.status == RunStatus.WAITING_FOR_APPROVAL:
            return AgentRunResult(state=next_state, messages=tuple(transcript))
        if next_state.resume_count > 0 or next_state.last_interrupted_at is not None:
            return await self.resume(run_id)
        return await self.run(next_state, transcript, _approval_resume=True)

    async def resume(self, run_id: UUID) -> AgentRunResult:
        """从 SQLite 恢复 interrupted 运行，或接管此前已重新入队的运行。

        如果进程在 interrupted -> queued 后、AgentRuntime 开始执行前退出，
        下次调用仍可从 queued + resume_count 状态安全接管。
        """
        if self._runtime_store is None:
            raise ValueError("resume() 必须配置 SQLiteRuntimeStore")
        if not isinstance(run_id, UUID):
            raise TypeError("run_id 必须是 UUID")

        state = self._runtime_store.get_run(run_id)
        if state is None:
            raise RunNotFoundError(f"run_id={run_id} 不存在")

        if (
            state.status == RunStatus.QUEUED
            and state.resume_count == 0
            and state.last_interrupted_at is None
        ):
            transcript = self._load_session_history(state)
            if self._approval_batch_ready(state, transcript):
                return await self.run(state, transcript, _approval_resume=True)

        coordinator = RecoveryCoordinator(self._runtime_store, clock=self._clock)
        if state.status != RunStatus.INTERRUPTED and not (
            state.status == RunStatus.QUEUED
            and state.resume_count > 0
            and state.last_interrupted_at is not None
        ):
            raise RunConflictError("只有 interrupted 或已恢复重新入队的任务才能继续执行")

        # 在状态变更前先完成当前工具注册策略预检；策略不再允许重放时，
        # 任务必须保持 interrupted，不能先重新入队再发现无法安全执行。
        plan = coordinator.inspect(run_id)
        if not plan.can_resume:
            raise RecoveryBlockedError(plan)
        transcript = self._load_session_history(state)
        self._validate_recovery_actions(plan, transcript)

        if state.status == RunStatus.INTERRUPTED:
            coordinator.resume(run_id)
            state = self._runtime_store.get_run(run_id)
            if state is None:
                raise RunNotFoundError(f"run_id={run_id} 不存在")
            plan = coordinator.inspect(run_id)

        if not plan.can_resume:
            raise RecoveryBlockedError(plan)
        if plan.state_revision != state.revision or plan.message_cursor != state.message_cursor:
            raise RunConflictError("恢复计划与当前运行快照不一致")
        return await self.run(state, transcript, _recovery_plan=plan)

    def _approval_batch_ready(self, state: RunState, transcript: Sequence[Message]) -> bool:
        """只检查最后一个调用批次。此前批次已消费的凭据不能授权或阻塞新调用。"""
        if (not self._runtime_store or not transcript
                or transcript[-1].role != MessageRole.ASSISTANT):
            return False
        call_ids = {call.id for call in transcript[-1].tool_calls}
        batch = [
            entry
            for entry in self._runtime_store.list_tool_approvals(state.run_id)
            if entry.binding.tool_call_id in call_ids
        ]
        return bool(batch) and all(
            entry.status != ToolApprovalStatus.PENDING and entry.consumed_at is None
            for entry in batch
        )

    def _load_session_history(self, state: RunState) -> list[Message]:
        """按 message_cursor 分页加载可重建的完整会话上下文。"""
        if self._runtime_store is None:
            raise ValueError("加载恢复上下文必须配置 SQLiteRuntimeStore")

        stored_messages = []
        after_sequence = 0
        while True:
            page = self._runtime_store.list_messages(
                state.session_id,
                after_sequence=after_sequence,
                limit=1000,
                through_sequence=state.message_cursor,
            )
            if not page:
                break
            stored_messages.extend(page)
            after_sequence = page[-1].sequence
            if len(page) < 1000:
                break
        return [stored.message for stored in stored_messages]

    def _validate_recovery_actions(
        self,
        plan: RecoveryPlan,
        transcript: Sequence[Message],
    ) -> None:
        """在重新入队前验证动作关联，并确保审批凭据不会被自动重放。"""
        if self._runtime_store is None:
            raise ValueError("恢复校验必须配置 SQLiteRuntimeStore")
        recovery_state = self._runtime_store.get_run(plan.run_id)
        if recovery_state is None:
            raise RunNotFoundError(f"run_id={plan.run_id} 不存在")
        calls = {
            call.id: call
            for message in transcript
            if message.role == MessageRole.ASSISTANT
            for call in message.tool_calls
        }
        for action in plan.actions:
            if action.kind == RecoveryActionKind.REUSE_RESULT:
                continue
            call = calls.get(action.tool_call_id)
            if call is None:
                issue = RecoveryIssue(
                    code="recovery_call_missing",
                    message="恢复动作引用的 assistant 工具调用不存在",
                    tool_call_id=action.tool_call_id,
                )
                blocked_plan = plan.model_copy(
                    update={
                        "issues": (*plan.issues, issue),
                        "validation": plan.validation.model_copy(
                            update={"tool_calls_reconciled": False}
                        ),
                    }
                )
                raise RecoveryBlockedError(blocked_plan)

            approval = self._runtime_store.get_tool_approval_for_call(
                plan.run_id,
                action.tool_call_id,
            )
            decision = self._dispatcher.evaluate_permission(
                recovery_state,
                call,
            )
            if action.kind == RecoveryActionKind.REPLAY:
                if (
                    decision is not None
                    and decision.action == PermissionAction.REQUIRE_APPROVAL
                    and approval is None
                ):
                    issue = RecoveryIssue(
                        code="approval_record_missing",
                        message="需要审批的执行记录缺少原始审批账本，不能自动重放",
                        tool_call_id=action.tool_call_id,
                    )
                    blocked_plan = plan.model_copy(
                        update={
                            "issues": (*plan.issues, issue),
                            "validation": plan.validation.model_copy(
                                update={"tool_calls_reconciled": False}
                            ),
                        }
                    )
                    raise RecoveryBlockedError(blocked_plan)
                if (
                    approval is not None
                    and approval.status == ToolApprovalStatus.APPROVED
                    and approval.consumed_at is not None
                ):
                    issue = RecoveryIssue(
                        code="approval_already_consumed",
                        message="该工具调用的审批凭据已消费，不能在崩溃恢复时自动重放",
                        tool_call_id=action.tool_call_id,
                    )
                    blocked_plan = plan.model_copy(
                        update={
                            "issues": (*plan.issues, issue),
                            "validation": plan.validation.model_copy(
                                update={"tool_calls_reconciled": False}
                            ),
                        }
                    )
                    raise RecoveryBlockedError(blocked_plan)
                try:
                    definition = self._dispatcher.registry.get(call.name)
                except LookupError:
                    continue  # 缺失工具不会执行，Dispatcher 会返回 tool_not_found。
                if not definition.replay_safe:
                    issue = RecoveryIssue(
                        code="replay_policy_changed",
                        message="当前工具注册策略不再允许重放该未完成调用",
                        tool_call_id=action.tool_call_id,
                    )
                    blocked_plan = plan.model_copy(
                        update={
                            "issues": (*plan.issues, issue),
                            "validation": plan.validation.model_copy(
                                update={"tool_calls_reconciled": False}
                            ),
                        }
                    )
                    raise RecoveryBlockedError(blocked_plan)

    async def _execute_recovery_actions(
        self,
        state: RunState,
        transcript: list[Message],
        plan: RecoveryPlan,
    ) -> tuple[RunState, list[Message], bool]:
        """按原始调用顺序执行恢复动作，并复用已提交结果。"""
        if self._runtime_store is None:
            raise ValueError("恢复动作执行必须配置 SQLiteRuntimeStore")

        calls = {
            call.id: call
            for message in transcript
            if message.role == MessageRole.ASSISTANT
            for call in message.tool_calls
        }
        executable_calls = tuple(
            calls[action.tool_call_id]
            for action in plan.actions
            if action.kind in {RecoveryActionKind.EXECUTE, RecoveryActionKind.REPLAY}
            and action.tool_call_id in calls
        )
        waiting = self._create_tool_approval_requests(state, executable_calls)
        if waiting is not None:
            return waiting, transcript, True

        for action in plan.actions:
            if action.kind == RecoveryActionKind.REUSE_RESULT:
                continue
            if action.kind == RecoveryActionKind.MANUAL_REVIEW:
                raise RecoveryBlockedError(plan)

            call = calls.get(action.tool_call_id)
            if call is None:
                raise RunConflictError("恢复动作引用的 assistant 工具调用不存在")
            invocation = self._runtime_store.get_tool_invocation(state.run_id, call.id)
            if invocation is None:
                raise RunConflictError("恢复动作对应的工具调用记录不存在")
            allow_replay = action.kind == RecoveryActionKind.REPLAY
            if action.kind == RecoveryActionKind.EXECUTE:
                if invocation.status not in {
                    ToolInvocationStatus.PREPARED,
                    ToolInvocationStatus.NOT_EXECUTED,
                }:
                    raise RunConflictError(
                        "首次执行动作对应的工具调用不再处于 prepared 或 not_executed"
                    )
            elif allow_replay and (
                invocation.status != ToolInvocationStatus.EXECUTING
                or not invocation.replay_safe
            ):
                raise RunConflictError("安全重放动作对应的工具调用状态或策略已变化")

            approval = self._runtime_store.get_tool_approval_for_call(state.run_id, call.id)
            decision = self._dispatcher.evaluate_permission(state, call)
            approval_id: UUID | None = None
            approval_binding: PermissionRequestBinding | None = None
            result: ToolResult | None = None
            if approval is not None:
                if (
                    decision is None
                    or decision.action != PermissionAction.REQUIRE_APPROVAL
                    or decision.approval_binding != approval.binding
                ):
                    result = ToolResult(
                        tool_call_id=call.id,
                        name=call.name,
                        error=ToolError(
                            code="approval_stale",
                            message="审批请求与当前权限策略不一致，工具未执行",
                        ),
                    )
                elif approval.status == ToolApprovalStatus.PENDING:
                    raise ToolApprovalConflictError("恢复时发现尚未处理的审批请求")
                elif approval.status == ToolApprovalStatus.REJECTED:
                    result = ToolResult(
                        tool_call_id=call.id,
                        name=call.name,
                        error=ToolError(
                            code="permission_denied",
                            message="用户拒绝了该工具调用",
                        ),
                    )
                elif approval.status == ToolApprovalStatus.APPROVED:
                    if approval.consumed_at is not None:
                        result = ToolResult(
                            tool_call_id=call.id,
                            name=call.name,
                            error=ToolError(
                                code="approval_already_consumed",
                                message="审批凭据已经消费，拒绝重复执行",
                            ),
                        )
                    else:
                        approval_id = approval.approval_id
                        approval_binding = approval.binding
            elif decision is not None and decision.action == PermissionAction.REQUIRE_APPROVAL:
                raise ToolApprovalConflictError("恢复时需要审批的调用没有审批记录")

            if result is None:
                def mark_execution_started(
                    started_call: ToolCall,
                    *,
                    state_snapshot: RunState = state,
                    allow_replay_snapshot: bool = allow_replay,
                    approved_id: UUID | None = approval_id,
                    approved_binding: PermissionRequestBinding | None = approval_binding,
                ) -> None:
                    """在恢复执行边界记录开始事件并消费审批凭据。"""
                    event = self._event_draft(
                        state_snapshot,
                        RuntimeEventType.TOOL_CALL_STARTED,
                        ToolCallStartedData(
                            tool_call_id=started_call.id,
                            name=started_call.name,
                        ),
                    )
                    lease = self._run_leases.get(state_snapshot.run_id)
                    self._runtime_store.mark_tool_invocation_started(
                        state_snapshot.run_id,
                        started_call.id,
                        event=event,
                        at=event.created_at,
                        allow_replay=allow_replay_snapshot,
                        approval_id=approved_id,
                        approval_binding=approved_binding,
                        lease_token=lease.lease_token if lease is not None else None,
                    )

                try:
                    self._stop_controller.check_runtime(state)
                    results = await self._dispatcher.dispatch(
                        state,
                        (call,),
                        on_execution_started=mark_execution_started,
                        budget_prechecked=True,
                        approved_permissions=(
                            {call.id: approval_binding}
                            if approval_binding is not None
                            else None
                        ),
                    )
                except asyncio.CancelledError as error:
                    self._persist_interrupted(state, error)
                    raise
                except StopRequested as error:
                    state = self._finish_for_stop_persisted(state, error)
                    return state, transcript, True
                except Exception:
                    previous_state = state
                    failed = self._fail(
                        state,
                        "recovery_tool_dispatch_failed",
                        "恢复期间工具调度发生未预期错误",
                    )
                    state = self._commit_failure(previous_state, failed)
                    return state, transcript, True

                if (
                    len(results) != 1
                    or not isinstance(results[0], ToolResult)
                    or results[0].tool_call_id != call.id
                    or results[0].name != call.name
                ):
                    previous_state = state
                    failed = self._fail(
                        state,
                        "recovery_tool_result_mismatch",
                        "恢复期间工具结果与原始调用无法正确关联",
                    )
                    state = self._commit_failure(previous_state, failed)
                    return state, transcript, True
                result = results[0]

            previous_state = state
            state = state.record_tool_results(1, at=self._now())
            tool_message = self._tool_message(result)
            if result.error is None:
                result_event = self._event_draft(
                    state,
                    RuntimeEventType.TOOL_CALL_COMPLETED,
                    ToolCallCompletedData(
                        tool_call_id=call.id,
                        result_message_id=tool_message.id,
                        name=call.name,
                    ),
                )
            else:
                result_event = self._event_draft(
                    state,
                    RuntimeEventType.TOOL_CALL_FAILED,
                    ToolCallFailedData(
                        tool_call_id=call.id,
                        name=call.name,
                        error_code=result.error.code,
                        message=result.error.message,
                    ),
                )
            result_draft = ToolInvocationResultDraft(
                tool_call_id=call.id,
                result_message_id=tool_message.id,
                result=result,
                finished_at=self._now(),
            )
            state = self._commit_update(
                previous_state,
                state,
                messages=(tool_message,),
                events=(result_event,),
                tool_invocation_results=(result_draft,),
            )
            transcript.append(tool_message)

        return state, transcript, False

    def _create_tool_approval_requests(
        self,
        state: RunState,
        calls: Sequence[ToolCall],
    ) -> RunState | None:
        """先评估整批调用；需要审批时在任何处理函数启动前暂停并持久化。"""
        if self._runtime_store is None or self._dispatcher.permission_engine is None:
            return None

        drafts: list[ToolApprovalDraft] = []
        for call in calls:
            decision = self._dispatcher.evaluate_permission(state, call)
            if decision is None or decision.action != PermissionAction.REQUIRE_APPROVAL:
                continue
            binding = decision.approval_binding
            if binding is None:
                raise ToolApprovalConflictError("require_approval 决策缺少审批绑定")
            existing = self._runtime_store.get_tool_approval_for_call(state.run_id, call.id)
            if existing is not None:
                if existing.status == ToolApprovalStatus.PENDING:
                    raise ToolApprovalConflictError("运行正在执行时发现未处理的审批请求")
                # 已处理的审批在恢复批次中验证；不能为同一调用创建第二张审批单。
                continue
            drafts.append(
                ToolApprovalDraft(
                    binding=binding,
                    created_at=self._now(),
                )
            )

        if not drafts:
            return None
        if state.status != RunStatus.RUNNING or state.pending_approvals:
            raise RunConflictError("只能为没有待审批项的 running 运行创建新审批请求")

        waiting = state.transition(
            RunStatus.WAITING_FOR_APPROVAL,
            at=self._now(),
            pending_approval_ids=tuple(draft.binding.tool_call_id for draft in drafts),
        )
        events = tuple(
            self._event_draft(
                waiting,
                RuntimeEventType.TOOL_APPROVAL_REQUIRED,
                ToolApprovalRequiredData(
                    approval_id=draft.approval_id,
                    tool_call_id=draft.binding.tool_call_id,
                    name=draft.binding.tool_name,
                ),
            )
            for draft in drafts
        )
        return self._commit_update(
            state,
            waiting,
            events=events,
            tool_approvals=tuple(drafts),
        )

    async def _execute_approved_tool_batch(
        self,
        state: RunState,
        transcript: list[Message],
    ) -> tuple[RunState, list[Message], bool]:
        """按原始 assistant 调用顺序执行已批准/拒绝的批次并逐项提交结果。"""
        if self._runtime_store is None:
            raise ValueError("审批后的工具执行必须配置 SQLiteRuntimeStore")
        if not transcript or transcript[-1].role != MessageRole.ASSISTANT:
            raise RunConflictError("审批恢复上下文必须以原始 assistant 消息结束")
        calls = transcript[-1].tool_calls
        if not calls:
            raise RunConflictError("审批恢复上下文没有原始工具调用")

        waiting = self._create_tool_approval_requests(state, calls)
        if waiting is not None:
            return waiting, transcript, True

        for call in calls:
            approval = self._runtime_store.get_tool_approval_for_call(state.run_id, call.id)
            decision = self._dispatcher.evaluate_permission(state, call)
            approval_id: UUID | None = None
            approval_binding: PermissionRequestBinding | None = None
            result: ToolResult | None = None

            if approval is not None:
                if (
                    decision is None
                    or decision.action != PermissionAction.REQUIRE_APPROVAL
                    or decision.approval_binding != approval.binding
                ):
                    result = ToolResult(
                        tool_call_id=call.id,
                        name=call.name,
                        error=ToolError(
                            code="approval_stale",
                            message="审批请求与当前权限策略不一致，工具未执行",
                        ),
                    )
                elif approval.status == ToolApprovalStatus.PENDING:
                    raise ToolApprovalConflictError("审批恢复时仍存在 pending 审批记录")
                elif approval.status == ToolApprovalStatus.REJECTED:
                    result = ToolResult(
                        tool_call_id=call.id,
                        name=call.name,
                        error=ToolError(
                            code="permission_denied",
                            message="用户拒绝了该工具调用",
                        ),
                    )
                elif approval.status == ToolApprovalStatus.APPROVED:
                    if approval.consumed_at is not None:
                        result = ToolResult(
                            tool_call_id=call.id,
                            name=call.name,
                            error=ToolError(
                                code="approval_already_consumed",
                                message="审批凭据已经消费，拒绝重复执行",
                            ),
                        )
                    else:
                        approval_id = approval.approval_id
                        approval_binding = approval.binding
            elif decision is not None and decision.action == PermissionAction.REQUIRE_APPROVAL:
                raise ToolApprovalConflictError("需要审批的工具调用没有持久化审批请求")

            if result is None:
                def mark_execution_started(
                    started_call: ToolCall,
                    *,
                    state_snapshot: RunState = state,
                    approved_id: UUID | None = approval_id,
                    approved_binding: PermissionRequestBinding | None = approval_binding,
                ) -> None:
                    """在处理函数启动前原子消费审批凭据并记录开始事件。"""
                    started_event = self._event_draft(
                        state_snapshot,
                        RuntimeEventType.TOOL_CALL_STARTED,
                        ToolCallStartedData(
                            tool_call_id=started_call.id,
                            name=started_call.name,
                        ),
                    )
                    lease = self._run_leases.get(state_snapshot.run_id)
                    self._runtime_store.mark_tool_invocation_started(
                        state_snapshot.run_id,
                        started_call.id,
                        event=started_event,
                        at=started_event.created_at,
                        approval_id=approved_id,
                        approval_binding=approved_binding,
                        lease_token=lease.lease_token if lease is not None else None,
                    )

                try:
                    self._stop_controller.check_runtime(state)
                    call_results = await self._dispatcher.dispatch(
                        state,
                        (call,),
                        on_execution_started=mark_execution_started,
                        budget_prechecked=True,
                        approved_permissions=(
                            {call.id: approval_binding}
                            if approval_binding is not None
                            else None
                        ),
                    )
                except asyncio.CancelledError as error:
                    self._persist_interrupted(state, error)
                    raise
                except StopRequested as error:
                    return self._finish_for_stop_persisted(state, error), transcript, True
                except (TypeError, ValueError):
                    failed = self._fail(
                        state,
                        "invalid_tool_calls",
                        "模型返回的工具调用无效，未执行该批操作",
                    )
                    return self._commit_failure(state, failed), transcript, True
                except Exception:
                    failed = self._fail(
                        state,
                        "tool_dispatch_failed",
                        "工具调度发生未预期错误",
                    )
                    return self._commit_failure(state, failed), transcript, True

                if (
                    len(call_results) != 1
                    or not isinstance(call_results[0], ToolResult)
                    or call_results[0].tool_call_id != call.id
                    or call_results[0].name != call.name
                ):
                    failed = self._fail(
                        state,
                        "tool_result_mismatch",
                        "工具调度结果与原始调用无法正确关联",
                    )
                    return self._commit_failure(state, failed), transcript, True
                result = call_results[0]

            previous_state = state
            state = state.record_tool_results(1, at=self._now())
            tool_message = self._tool_message(result)
            if result.error is None:
                result_event = self._event_draft(
                    state,
                    RuntimeEventType.TOOL_CALL_COMPLETED,
                    ToolCallCompletedData(
                        tool_call_id=call.id,
                        result_message_id=tool_message.id,
                        name=call.name,
                    ),
                )
            else:
                result_event = self._event_draft(
                    state,
                    RuntimeEventType.TOOL_CALL_FAILED,
                    ToolCallFailedData(
                        tool_call_id=call.id,
                        name=call.name,
                        error_code=result.error.code,
                        message=result.error.message,
                    ),
                )
            result_draft = ToolInvocationResultDraft(
                tool_call_id=call.id,
                result_message_id=tool_message.id,
                result=result,
                finished_at=self._now(),
            )
            state = self._commit_update(
                previous_state,
                state,
                messages=(tool_message,),
                events=(result_event,),
                tool_invocation_results=(result_draft,),
            )
            transcript.append(tool_message)

        return state, transcript, False

    def _now(self) -> datetime:
        """读取注入时钟并规范化为 UTC。"""
        return normalize_utc_timestamp(self._clock(), "clock")

    def _event_draft(
        self,
        state: RunState,
        event_type: RuntimeEventType,
        data: RuntimeEventData,
    ) -> RuntimeEventDraft:
        """创建与即将提交的状态版本关联的事件草稿。"""
        return RuntimeEventDraft(
            run_id=state.run_id,
            session_id=state.session_id,
            type=event_type,
            created_at=self._now(),
            state_revision=state.revision,
            data=data,
        )

    def _commit_update(
        self,
        previous_state: RunState,
        state: RunState,
        *,
        messages: Sequence[Message] = (),
        events: Sequence[RuntimeEventDraft] = (),
        tool_invocations: Sequence[ToolInvocationDraft] = (),
        tool_invocation_results: Sequence[ToolInvocationResultDraft] = (),
        tool_approvals: Sequence[ToolApprovalDraft] = (),
        tool_approval_resolutions: Sequence[ToolApprovalResolutionDraft] = (),
    ) -> RunState:
        """在持久化模式下原子提交状态、消息和事件；内存模式直接返回状态。"""
        if self._runtime_store is None:
            return state

        message_items = tuple(messages)
        expected_session_sequence = (
            self._runtime_store.latest_message_sequence(state.session_id)
            if message_items
            else None
        )
        committed_state, _, _ = self._runtime_store.commit_run_update(
            state,
            expected_revision=previous_state.revision,
            messages=message_items,
            events=tuple(events),
            tool_invocations=tuple(tool_invocations),
            tool_invocation_results=tuple(tool_invocation_results),
            tool_approvals=tuple(tool_approvals),
            tool_approval_resolutions=tuple(tool_approval_resolutions),
            expected_session_sequence=expected_session_sequence,
            lease_token=(
                self._run_leases[state.run_id].lease_token
                if state.run_id in self._run_leases
                else None
            ),
        )
        return committed_state

    def _commit_failure(
        self,
        previous_state: RunState,
        state: RunState,
        *,
        messages: Sequence[Message] = (),
    ) -> RunState:
        """原子持久化失败终态、相关消息及脱敏错误事件。"""
        if self._runtime_store is None:
            return state
        if state.failure is None:
            raise ValueError("failed 状态必须包含 failure")
        event = self._event_draft(
            state,
            RuntimeEventType.RUN_FAILED,
            RunFailedData(
                error_code=state.failure.code,
                message=state.failure.message,
            ),
        )
        return self._commit_update(
            previous_state,
            state,
            messages=messages,
            events=(event,),
        )

    def _finish_for_stop_persisted(
        self,
        state: RunState,
        error: StopRequested,
    ) -> RunState:
        """将停止请求转换为终态，并在持久化模式下逐个提交状态迁移。"""
        if self._runtime_store is None:
            return self._finish_for_stop(state, error)

        if error.reason == StopReason.CANCELLED:
            cancelling = state.transition(RunStatus.CANCELLING, at=self._now())
            status_event = self._event_draft(
                cancelling,
                RuntimeEventType.RUN_STATUS_CHANGED,
                RunStatusChangedData(
                    from_status=state.status,
                    to_status=RunStatus.CANCELLING,
                    reason=str(error),
                ),
            )
            cancelling = self._commit_update(
                state,
                cancelling,
                events=(status_event,),
            )

            cancelled = cancelling.transition(RunStatus.CANCELLED, at=self._now())
            cancelled_event = self._event_draft(
                cancelled,
                RuntimeEventType.RUN_CANCELLED,
                RunCancelledData(requested_by="user", reason="运行收到取消请求"),
            )
            return self._commit_update(
                cancelling,
                cancelled,
                events=(cancelled_event,),
            )

        failed = self._finish_for_stop(state, error)
        return self._commit_failure(state, failed)

    def _persist_interrupted(
        self,
        state: RunState,
        cancellation: asyncio.CancelledError,
    ) -> None:
        """外部取消协程时记录 interrupted，保留后续恢复协调所需的状态。"""
        if self._runtime_store is None or state.status != RunStatus.RUNNING:
            return

        interrupted = state.transition(RunStatus.INTERRUPTED, at=self._now())
        event = self._event_draft(
            interrupted,
            RuntimeEventType.RUN_INTERRUPTED,
            RunInterruptedData(reason="运行任务收到外部取消信号"),
        )
        try:
            self._commit_update(state, interrupted, events=(event,))
        except Exception:
            # 取消信号必须继续传播；持久化失败附加到取消异常供调用方记录。
            cancellation.add_note("运行中断状态未能持久化，请检查数据库连接")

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
