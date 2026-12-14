"""定义运行任务的持久化状态、预算和状态迁移规则。"""

from datetime import UTC, datetime
from decimal import Decimal
from enum import StrEnum
from typing import Literal
from uuid import UUID, uuid4

from pydantic import Field, field_validator, model_validator

from forge.base import ImmutableModel
from forge.models.token_usage import TokenUsage
from forge.validation import (
    MACHINE_CODE_MAX_LENGTH,
    MACHINE_CODE_PATTERN,
    normalize_utc_timestamp,
    validate_non_blank,
    validate_trimmed_name,
)


class RunStatus(StrEnum):
    """运行任务的生命周期状态。"""

    QUEUED = "queued"  # 已创建，等待调度器开始执行。
    RUNNING = "running"  # 正在执行模型请求或工具操作。
    WAITING_FOR_APPROVAL = "waiting_for_approval"  # 工具调用等待用户审批。
    WAITING_FOR_INPUT = "waiting_for_input"  # 等待用户补充任务所需信息。
    CANCELLING = "cancelling"  # 已请求取消，正在清理执行资源。
    COMPLETED = "completed"  # 任务成功结束。
    FAILED = "failed"  # 任务因不可恢复错误结束。
    CANCELLED = "cancelled"  # 取消流程完成。
    INTERRUPTED = "interrupted"  # 进程中断，等待恢复协调器检查。


# 这些状态都意味着运行至少启动过一次，因此必须保留 started_at。
# QUEUED 和尚未启动就被取消的任务不属于该集合。
_STARTED_STATUSES = frozenset(
    {
        RunStatus.RUNNING,
        RunStatus.WAITING_FOR_APPROVAL,
        RunStatus.WAITING_FOR_INPUT,
        RunStatus.CANCELLING,
        RunStatus.COMPLETED,
        RunStatus.FAILED,
        RunStatus.INTERRUPTED,
    }
)
# 终态不可再次迁移；只有成功、失败和取消完成属于终态。
_TERMINAL_STATUSES = frozenset(
    {
        RunStatus.COMPLETED,
        RunStatus.FAILED,
        RunStatus.CANCELLED,
    }
)
# 生命周期状态迁移白名单；等待输入、审批和恢复还需经过专用方法校验。
_ALLOWED_TRANSITIONS: dict[RunStatus, frozenset[RunStatus]] = {
    RunStatus.QUEUED: frozenset({RunStatus.RUNNING, RunStatus.CANCELLED}),
    RunStatus.RUNNING: frozenset(
        {
            RunStatus.WAITING_FOR_APPROVAL,
            RunStatus.WAITING_FOR_INPUT,
            RunStatus.CANCELLING,
            RunStatus.COMPLETED,
            RunStatus.FAILED,
            RunStatus.INTERRUPTED,
        }
    ),
    RunStatus.WAITING_FOR_APPROVAL: frozenset({RunStatus.CANCELLED}),
    RunStatus.WAITING_FOR_INPUT: frozenset({RunStatus.CANCELLED}),
    RunStatus.CANCELLING: frozenset({RunStatus.CANCELLED}),
    RunStatus.INTERRUPTED: frozenset({RunStatus.FAILED, RunStatus.CANCELLED}),
    RunStatus.COMPLETED: frozenset(),
    RunStatus.FAILED: frozenset(),
    RunStatus.CANCELLED: frozenset(),
}


class PlanStepStatus(StrEnum):
    """运行计划中单个步骤的状态。"""

    PENDING = "pending"  # 尚未开始。
    IN_PROGRESS = "in_progress"  # 正在执行。
    COMPLETED = "completed"  # 已成功完成。
    SKIPPED = "skipped"  # 根据计划或执行结果主动跳过。
    BLOCKED = "blocked"  # 前置条件未满足，暂时无法执行。


class RunPlanStep(ImmutableModel):
    """不可变的计划步骤快照。"""


    id: UUID = Field(default_factory=uuid4, description="计划步骤唯一标识")
    title: str = Field(min_length=1, max_length=256, description="步骤标题")
    description: str | None = Field(
        default=None,
        max_length=4000,
        description="步骤说明",
    )
    status: PlanStepStatus = Field(
        default=PlanStepStatus.PENDING,
        description="步骤当前状态",
    )

    @field_validator("title")
    @classmethod
    def validate_title(cls, value: str) -> str:
        """标题不能只有空白字符或带首尾空白。"""
        return validate_trimmed_name(value, "计划步骤标题")


class RunPlan(ImmutableModel):
    """运行任务的结构化计划。"""


    goal: str = Field(min_length=1, max_length=4000, description="计划对应的用户目标")
    steps: tuple[RunPlanStep, ...] = Field(
        default_factory=tuple,
        description="按执行顺序排列的计划步骤",
    )

    @field_validator("goal")
    @classmethod
    def validate_goal(cls, value: str) -> str:
        """计划目标不能只有空白字符。"""
        return validate_non_blank(value, "goal", message="计划目标不能为空")

    @model_validator(mode="after")
    def validate_unique_step_ids(self) -> "RunPlan":
        """同一计划中的步骤标识必须唯一。"""
        step_ids = [step.id for step in self.steps]
        if len(step_ids) != len(set(step_ids)):
            raise ValueError("计划步骤 ID 不能重复")
        return self


class RunBudget(ImmutableModel):
    """单次运行必须明确配置的资源上限。"""


    max_model_steps: int = Field(
        gt=0,
        strict=True,
        description="允许的最大模型轮数",
    )
    max_runtime_seconds: int = Field(
        gt=0,
        strict=True,
        description="允许的最大墙钟运行时长（秒）",
    )
    max_tool_calls: int = Field(
        gt=0,
        strict=True,
        description="允许的最大工具调用次数",
    )
    max_concurrent_tools: int = Field(
        gt=0,
        strict=True,
        description="允许的最大并发工具数",
    )
    max_tool_output_bytes: int = Field(
        gt=0,
        strict=True,
        description="单次工具输出允许的最大字节数",
    )
    max_input_tokens: int | None = Field(
        default=None,
        gt=0,
        strict=True,
        description="可选的最大输入 Token 数",
    )
    max_output_tokens: int | None = Field(
        default=None,
        gt=0,
        strict=True,
        description="可选的最大输出 Token 数",
    )
    max_estimated_cost_usd: Decimal | None = Field(
        default=None,
        description="可选的预估费用上限（美元）",
    )

    @field_validator("max_estimated_cost_usd")
    @classmethod
    def validate_estimated_cost(cls, value: Decimal | None) -> Decimal | None:
        """费用上限必须是有限的非负数。"""
        if value is not None and (not value.is_finite() or value < 0):
            raise ValueError("费用上限必须是有限的非负数")
        return value


class RunFailure(ImmutableModel):
    """可持久化且经过脱敏的运行失败摘要。"""


    code: str = Field(
        min_length=1,
        max_length=MACHINE_CODE_MAX_LENGTH,
        pattern=MACHINE_CODE_PATTERN,
        description="稳定的机器可读失败代码",
    )
    message: str = Field(
        min_length=1,
        max_length=4000,
        description="经过脱敏处理的失败描述",
    )

    @field_validator("message")
    @classmethod
    def validate_message(cls, value: str) -> str:
        """失败描述不能只有空白字符。"""
        return validate_non_blank(value, "message", message="失败描述不能为空")


class ResumeValidation(ImmutableModel):
    """恢复协调器对中断任务执行的外部安全检查结果。"""


    checkpoint_verified: bool = Field(
        strict=True,
        description="最近检查点或初始持久化输入已验证",
    )
    tool_calls_reconciled: bool = Field(
        strict=True,
        description="所有未完成工具调用均已安全对账",
    )
    budget_available: bool = Field(
        strict=True,
        description="剩余运行预算仍然有效",
    )

    def require_safe(self) -> None:
        """拒绝任何一项恢复前置检查未通过的任务。"""
        failed_checks = [
            name
            for name, passed in (
                ("checkpoint_verified", self.checkpoint_verified),
                ("tool_calls_reconciled", self.tool_calls_reconciled),
                ("budget_available", self.budget_available),
            )
            if not passed
        ]
        if failed_checks:
            raise ValueError(f"任务恢复校验未通过：{', '.join(failed_checks)}")


class RunState(ImmutableModel):
    """不可变的运行任务状态快照；状态变化必须通过显式方法创建新版本。"""


    schema_version: Literal[1] = Field(
        default=1,
        description="持久化数据结构版本",
    )
    run_id: UUID = Field(default_factory=uuid4, description="运行任务唯一标识")
    session_id: UUID = Field(description="所属会话标识")
    project_id: UUID | None = Field(
        default=None,
        description="已授权项目或工作区标识；非项目任务可以为空",
    )
    retry_of_run_id: UUID | None = Field(
        default=None,
        description="本次运行重试的原始失败运行标识",
    )
    status: RunStatus = Field(
        default=RunStatus.QUEUED,
        description="运行任务当前生命周期状态",
    )
    revision: int = Field(
        default=0,
        ge=0,
        strict=True,
        description="单调递增的状态版本，用于持久化乐观并发控制",
    )
    message_cursor: int = Field(
        default=0,
        ge=0,
        strict=True,
        description="该运行最后关联的会话消息序号；0 表示尚无关联消息",
    )
    plan: RunPlan | None = Field(
        default=None,
        description="可选的结构化任务计划",
    )
    step_count: int = Field(
        default=0,
        ge=0,
        strict=True,
        description="已消耗的模型轮数",
    )
    tool_call_count: int = Field(
        default=0,
        ge=0,
        strict=True,
        description="已预留的工具调用次数，模型请求工具后立即计入预算",
    )
    tool_result_count: int = Field(
        default=0,
        ge=0,
        strict=True,
        description="已完成并纳入运行状态的工具结果数量",
    )
    token_usage: TokenUsage = Field(
        default_factory=TokenUsage,
        description="已知的累计 Token 用量；供应商未提供的计数保持为空",
    )
    budget: RunBudget = Field(description="本次运行必须明确配置的资源上限")
    pending_approvals: tuple[UUID, ...] = Field(
        default_factory=tuple,
        description="当前等待用户决策的 Forge 内部 ToolCall ID",
    )
    pending_input_id: UUID | None = Field(
        default=None,
        description="当前等待用户补充信息的请求标识",
    )
    checkpoint_seq: int = Field(
        default=0,
        ge=0,
        strict=True,
        description="最近成功持久化的检查点序号；0 表示尚无检查点",
    )
    resume_count: int = Field(
        default=0,
        ge=0,
        strict=True,
        description="从 interrupted 恢复并重新入队的次数",
    )
    failure: RunFailure | None = Field(
        default=None,
        description="任务失败时保存的脱敏错误摘要",
    )
    created_at: datetime = Field(
        default_factory=lambda: datetime.now(UTC),
        description="运行任务创建时间",
    )
    updated_at: datetime = Field(
        default_factory=lambda: datetime.now(UTC),
        description="最近一次状态或进度持久化时间",
    )
    started_at: datetime | None = Field(
        default=None,
        description="首次开始执行的时间；恢复后保留原值",
    )
    finished_at: datetime | None = Field(
        default=None,
        description="进入 completed、failed 或 cancelled 的时间",
    )
    cancel_requested_at: datetime | None = Field(
        default=None,
        description="用户或运行时请求取消的时间",
    )
    last_interrupted_at: datetime | None = Field(
        default=None,
        description="最近一次被检测为进程中断的时间",
    )

    @field_validator(
        "created_at",
        "updated_at",
        "started_at",
        "finished_at",
        "cancel_requested_at",
        "last_interrupted_at",
    )
    @classmethod
    def normalize_timestamps(cls, value: datetime | None, info: object) -> datetime | None:
        """所有持久化时间戳都必须带时区并统一为 UTC。"""
        if value is None:
            return None
        field_name = getattr(info, "field_name", "timestamp")
        return normalize_utc_timestamp(value, field_name)

    @model_validator(mode="after")
    def validate_state_consistency(self) -> "RunState":
        """拒绝状态与其生命周期字段互相矛盾的快照。"""
        if self.retry_of_run_id == self.run_id:
            raise ValueError("retry_of_run_id 不能指向自身")

        if self.tool_result_count > self.tool_call_count:
            raise ValueError("tool_result_count 不能超过 tool_call_count")

        if self.updated_at < self.created_at:
            raise ValueError("updated_at 不能早于 created_at")

        if self.started_at is not None and self.started_at < self.created_at:
            raise ValueError("started_at 不能早于 created_at")

        if self.finished_at is not None:
            if self.finished_at < self.created_at:
                raise ValueError("finished_at 不能早于 created_at")
            if self.started_at is not None and self.finished_at < self.started_at:
                raise ValueError("finished_at 不能早于 started_at")
            if self.finished_at > self.updated_at:
                raise ValueError("finished_at 不能晚于 updated_at")

        if self.last_interrupted_at is not None:
            if self.started_at is None or self.last_interrupted_at < self.started_at:
                raise ValueError("last_interrupted_at 必须晚于 started_at")
            if self.last_interrupted_at > self.updated_at:
                raise ValueError("last_interrupted_at 不能晚于 updated_at")

        if self.cancel_requested_at is not None:
            if self.cancel_requested_at < self.created_at:
                raise ValueError("cancel_requested_at 不能早于 created_at")
            if self.started_at is not None and self.cancel_requested_at < self.started_at:
                raise ValueError("cancel_requested_at 不能早于 started_at")
            if self.cancel_requested_at > self.updated_at:
                raise ValueError("cancel_requested_at 不能晚于 updated_at")
            if self.finished_at is not None and self.cancel_requested_at > self.finished_at:
                raise ValueError("cancel_requested_at 不能晚于 finished_at")

        if self.status in _STARTED_STATUSES and self.started_at is None:
            raise ValueError(f"status={self.status.value} 时必须提供 started_at")

        if self.status in _TERMINAL_STATUSES and self.finished_at is None:
            raise ValueError(f"status={self.status.value} 时必须提供 finished_at")
        if self.status not in _TERMINAL_STATUSES and self.finished_at is not None:
            raise ValueError("非终态不能设置 finished_at")

        if self.status == RunStatus.WAITING_FOR_APPROVAL:
            if not self.pending_approvals:
                raise ValueError("waiting_for_approval 必须包含待审批的工具调用")
        elif self.pending_approvals:
            raise ValueError("pending_approvals 只能用于 waiting_for_approval")

        if len(self.pending_approvals) != len(set(self.pending_approvals)):
            raise ValueError("pending_approvals 不能包含重复 ID")

        if self.status == RunStatus.WAITING_FOR_INPUT:
            if self.pending_input_id is None:
                raise ValueError("waiting_for_input 必须包含 pending_input_id")
        elif self.pending_input_id is not None:
            raise ValueError("pending_input_id 只能用于 waiting_for_input")

        if self.status == RunStatus.FAILED:
            if self.failure is None:
                raise ValueError("failed 状态必须包含 failure")
        elif self.failure is not None:
            raise ValueError("failure 只能用于 failed 状态")

        if self.status in {RunStatus.CANCELLING, RunStatus.CANCELLED}:
            if self.cancel_requested_at is None:
                raise ValueError(f"status={self.status.value} 时必须提供 cancel_requested_at")
        elif self.cancel_requested_at is not None:
            raise ValueError("cancel_requested_at 只能用于 cancelling 或 cancelled")

        if self.status == RunStatus.INTERRUPTED and self.last_interrupted_at is None:
            raise ValueError("interrupted 状态必须包含 last_interrupted_at")

        return self

    def _replace(self, *, at: datetime | None = None, **updates: object) -> "RunState":
        """创建 revision 加一的新快照，并拒绝时间倒退。"""
        timestamp = normalize_utc_timestamp(at or datetime.now(UTC), "at")
        if timestamp < self.updated_at:
            raise ValueError("状态更新时间不能早于当前 updated_at")

        data = self.model_dump(mode="python")
        data.update(updates)
        data["updated_at"] = timestamp
        data["revision"] = self.revision + 1
        return RunState.model_validate(data)

    def transition(
        self,
        target: RunStatus,
        *,
        at: datetime | None = None,
        pending_approval_ids: tuple[UUID, ...] = (),
        pending_input_id: UUID | None = None,
        failure: RunFailure | None = None,
    ) -> "RunState":
        """执行不涉及用户输入或恢复校验的合法状态迁移。"""
        target = RunStatus(target)
        if target not in _ALLOWED_TRANSITIONS[self.status]:
            raise ValueError(
                f"不允许状态迁移：{self.status.value} -> {target.value}；"
                "等待状态、任务恢复必须使用专用方法"
            )

        approval_ids = tuple(pending_approval_ids)
        if target == RunStatus.WAITING_FOR_APPROVAL:
            if not approval_ids:
                raise ValueError("进入 waiting_for_approval 必须提供待审批的工具调用 ID")
            if len(approval_ids) != len(set(approval_ids)):
                raise ValueError("待审批的工具调用 ID 不能重复")
        elif approval_ids:
            raise ValueError("只有进入 waiting_for_approval 时才能提供待审批 ID")

        if target == RunStatus.WAITING_FOR_INPUT and pending_input_id is None:
            raise ValueError("进入 waiting_for_input 必须提供 pending_input_id")
        if target != RunStatus.WAITING_FOR_INPUT and pending_input_id is not None:
            raise ValueError("只有进入 waiting_for_input 时才能提供 pending_input_id")

        if target == RunStatus.FAILED and failure is None:
            raise ValueError("进入 failed 状态必须提供 failure")
        if target != RunStatus.FAILED and failure is not None:
            raise ValueError("只有进入 failed 状态时才能提供 failure")

        timestamp = at or datetime.now(UTC)
        updates: dict[str, object] = {
            "status": target,
            "pending_approvals": approval_ids,
            "pending_input_id": pending_input_id,
            "failure": failure,
        }

        if target == RunStatus.RUNNING and self.started_at is None:
            updates["started_at"] = timestamp
        if target in _TERMINAL_STATUSES:
            updates["finished_at"] = timestamp
        if target == RunStatus.CANCELLING:
            updates["cancel_requested_at"] = timestamp
        elif target == RunStatus.CANCELLED:
            updates["cancel_requested_at"] = self.cancel_requested_at or timestamp
        if target == RunStatus.INTERRUPTED:
            updates["last_interrupted_at"] = timestamp

        return self._replace(at=timestamp, **updates)

    def resolve_approval(
        self,
        tool_call_id: UUID,
        *,
        at: datetime | None = None,
    ) -> "RunState":
        """记录一个审批已处理；最后一个审批处理完毕后重新排队。"""
        if self.status != RunStatus.WAITING_FOR_APPROVAL:
            raise ValueError("只有 waiting_for_approval 状态才能处理审批")
        if tool_call_id not in self.pending_approvals:
            raise ValueError("该工具调用不属于当前待审批列表")

        remaining = tuple(
            pending_id for pending_id in self.pending_approvals if pending_id != tool_call_id
        )
        updates: dict[str, object] = {"pending_approvals": remaining}
        if not remaining:
            # 审批决策本身不持有 Worker 租约；恢复执行前必须重新排队并认领。
            updates["status"] = RunStatus.QUEUED
        return self._replace(at=at, **updates)

    def provide_input(
        self,
        message_sequence: int,
        *,
        at: datetime | None = None,
    ) -> "RunState":
        """关联已持久化的用户补充消息，并恢复运行。"""
        if self.status != RunStatus.WAITING_FOR_INPUT:
            raise ValueError("只有 waiting_for_input 状态才能接收补充信息")
        if message_sequence <= self.message_cursor:
            raise ValueError("用户补充消息序号必须大于当前 message_cursor")
        return self._replace(
            at=at,
            status=RunStatus.RUNNING,
            pending_input_id=None,
            message_cursor=message_sequence,
        )

    def resume(
        self,
        validation: ResumeValidation,
        *,
        at: datetime | None = None,
    ) -> "RunState":
        """只有恢复协调器完成全部外部校验后，才能将中断任务重新入队。"""
        if self.status != RunStatus.INTERRUPTED:
            raise ValueError("只有 interrupted 状态才能恢复")
        validation.require_safe()
        return self._replace(
            at=at,
            status=RunStatus.QUEUED,
            resume_count=self.resume_count + 1,
        )

    def advance_message_cursor(
        self,
        message_sequence: int,
        *,
        at: datetime | None = None,
    ) -> "RunState":
        """推进该运行已关联的会话消息位置。"""
        if self.status in _TERMINAL_STATUSES:
            raise ValueError("终态运行不能再关联新消息")
        if message_sequence <= self.message_cursor:
            raise ValueError("message_cursor 必须严格递增")
        return self._replace(at=at, message_cursor=message_sequence)

    def record_model_step(
        self,
        usage: TokenUsage | None,
        *,
        tool_call_count: int = 0,
        at: datetime | None = None,
    ) -> "RunState":
        """记录模型响应、已请求的工具调用数量和可确认的 Token 用量。"""
        if self.status != RunStatus.RUNNING:
            raise ValueError("只有 running 状态的任务才能记录模型轮数")
        if self.step_count >= self.budget.max_model_steps:
            raise ValueError("模型轮数已达到预算上限")
        if usage is not None and not isinstance(usage, TokenUsage):
            raise TypeError("usage 必须是 TokenUsage 或 None")
        if (
            isinstance(tool_call_count, bool)
            or not isinstance(tool_call_count, int)
            or tool_call_count < 0
        ):
            raise ValueError("tool_call_count 必须是非负整数")
        if self.tool_call_count + tool_call_count > self.budget.max_tool_calls:
            raise ValueError("工具调用数量超过预算上限")

        # 首轮响应直接作为累计值；后续任一轮未知时，累计值也必须保持未知。
        def accumulate(field_name: str) -> int | None:
            current = getattr(self.token_usage, field_name)
            observed = getattr(usage, field_name) if usage is not None else None
            if self.step_count == 0:
                return observed
            if current is None or observed is None:
                return None
            return current + observed

        total_usage = TokenUsage(
            input_tokens=accumulate("input_tokens"),
            output_tokens=accumulate("output_tokens"),
        )
        return self._replace(
            at=at,
            step_count=self.step_count + 1,
            tool_call_count=self.tool_call_count + tool_call_count,
            token_usage=total_usage,
        )

    def record_tool_calls(
        self,
        count: int,
        *,
        at: datetime | None = None,
    ) -> "RunState":
        """记录一批已经交给 ToolDispatcher 处理的调用数量。"""
        if self.status != RunStatus.RUNNING:
            raise ValueError("只有 running 状态的任务才能记录工具调用")
        if isinstance(count, bool) or not isinstance(count, int) or count <= 0:
            raise ValueError("工具调用数量必须是正整数")
        if self.tool_call_count + count > self.budget.max_tool_calls:
            raise ValueError("工具调用数量超过预算上限")
        return self._replace(at=at, tool_call_count=self.tool_call_count + count)

    def record_tool_results(
        self,
        count: int,
        *,
        at: datetime | None = None,
    ) -> "RunState":
        """记录已经与 tool 消息一起提交的结果数量。"""
        if self.status != RunStatus.RUNNING:
            raise ValueError("只有 running 状态的任务才能记录工具结果")
        if isinstance(count, bool) or not isinstance(count, int) or count <= 0:
            raise ValueError("工具结果数量必须是正整数")
        if self.tool_result_count + count > self.tool_call_count:
            raise ValueError("已持久化工具结果不能超过已预留工具调用数")
        return self._replace(
            at=at,
            tool_result_count=self.tool_result_count + count,
        )

    def record_tool_reconciliation(
        self,
        *,
        result_message_sequence: int | None = None,
        at: datetime | None = None,
    ) -> "RunState":
        """记录 interrupted 运行中的人工对账结果及可选 tool 消息。"""
        if self.status != RunStatus.INTERRUPTED:
            raise ValueError("只有 interrupted 状态的任务才能记录人工工具对账")
        updates: dict[str, object] = {}
        if result_message_sequence is not None:
            if (
                isinstance(result_message_sequence, bool)
                or not isinstance(result_message_sequence, int)
                or result_message_sequence <= self.message_cursor
            ):
                raise ValueError("人工对账结果消息序号必须严格大于 message_cursor")
            if self.tool_result_count >= self.tool_call_count:
                raise ValueError("已对账的工具结果不能超过已预留工具调用数")
            updates["tool_result_count"] = self.tool_result_count + 1
            updates["message_cursor"] = result_message_sequence
        return self._replace(at=at, **updates)

    def record_checkpoint(self, *, at: datetime | None = None) -> "RunState":
        """记录一个已成功持久化的连续检查点序号。"""
        if self.status not in {
            RunStatus.RUNNING,
            RunStatus.WAITING_FOR_APPROVAL,
            RunStatus.WAITING_FOR_INPUT,
        }:
            raise ValueError("当前状态不允许创建检查点")
        return self._replace(at=at, checkpoint_seq=self.checkpoint_seq + 1)
