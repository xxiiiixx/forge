"""共享 SQLite 数据库中的运行状态、会话消息与事件事务。"""

import hashlib
import json
import math
import sqlite3
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from pathlib import Path
from uuid import UUID, uuid4

from pydantic import Field, field_validator, model_validator

from forge.base import ImmutableModel
from forge.events import (
    RunInterruptedData,
    RuntimeEvent,
    RuntimeEventType,
    ToolApprovalOutcome,
    ToolApprovalRequiredData,
    ToolApprovalResolvedData,
    ToolCallCompletedData,
    ToolCallFailedData,
    ToolCallReconciledData,
    ToolCallReconciliationOutcome,
    ToolCallStartedData,
)
from forge.models import Message, MessageRole, RunState, RunStatus, ToolCall, ToolResult
from forge.models.approval import PermissionRequestBinding
from forge.persistence.event_store import RuntimeEventDraft, SQLiteEventStore
from forge.validation import normalize_utc_timestamp, validate_trimmed_name


class RuntimeStoreError(RuntimeError):
    """运行状态或会话消息仓储操作失败。"""


class RunNotFoundError(RuntimeStoreError, LookupError):
    """指定运行任务不存在。"""


class RunConflictError(RuntimeStoreError):
    """运行任务 revision 或所属会话发生冲突。"""


class MessageConflictError(RuntimeStoreError):
    """同一消息 ID 对应不同内容或不同运行归属。"""


class MessageSequenceConflictError(RuntimeStoreError):
    """会话消息游标已变化，拒绝基于过期游标追加消息。"""


class ToolInvocationConflictError(RuntimeStoreError):
    """工具调用记录的生命周期、参数或结果关联发生冲突。"""


class ToolApprovalConflictError(RuntimeStoreError):
    """工具审批请求的绑定、状态或一次性决策发生冲突。"""


class WorkspaceChangeReviewConflictError(RuntimeStoreError):
    """工作区审查证据与工具调用或既有账本记录发生冲突。"""


class WorkspaceRegistrationConflictError(RuntimeStoreError):
    """同一安全主体的工作区名称、根路径或唯一标识发生冲突。"""


class WorkerLeaseConflictError(RuntimeStoreError):
    """Worker 标识仍被一个有效租约占用。"""


class WorkerLeaseLostError(RuntimeStoreError):
    """Worker 心跳租约已过期或 fencing token 已失效。"""


class RunLeaseConflictError(RuntimeStoreError):
    """运行任务已被其他有效 Worker 认领。"""


class RunLeaseLostError(RuntimeStoreError):
    """运行租约已过期或 fencing token 已失效。"""


class WorkerLease(ImmutableModel):
    """Worker 进程当前持有的心跳租约。"""

    worker_id: str = Field(min_length=1, max_length=128)
    lease_token: UUID
    registered_at: datetime
    heartbeat_at: datetime
    expires_at: datetime

    @field_validator("worker_id")
    @classmethod
    def validate_worker_id(cls, value: str) -> str:
        if not value or value != value.strip():
            raise ValueError("worker_id 不能为空或包含首尾空白")
        return value

    @field_validator("registered_at", "heartbeat_at", "expires_at")
    @classmethod
    def normalize_timestamps(cls, value: datetime, info: object) -> datetime:
        return normalize_utc_timestamp(value, getattr(info, "field_name", "timestamp"))

    @model_validator(mode="after")
    def validate_lease_window(self) -> "WorkerLease":
        if self.heartbeat_at < self.registered_at:
            raise ValueError("Worker 心跳时间不能早于注册时间")
        if self.expires_at <= self.heartbeat_at:
            raise ValueError("Worker 租约过期时间必须晚于心跳时间")
        return self


class RunLease(ImmutableModel):
    """单个运行任务的 fencing 租约。"""

    run_id: UUID
    worker_id: str = Field(min_length=1, max_length=128)
    worker_lease_token: UUID
    lease_token: UUID
    generation: int = Field(gt=0, strict=True)
    acquired_at: datetime
    heartbeat_at: datetime
    expires_at: datetime

    @field_validator("worker_id")
    @classmethod
    def validate_worker_id(cls, value: str) -> str:
        if not value or value != value.strip():
            raise ValueError("worker_id 不能为空或包含首尾空白")
        return value

    @field_validator("acquired_at", "heartbeat_at", "expires_at")
    @classmethod
    def normalize_timestamps(cls, value: datetime, info: object) -> datetime:
        return normalize_utc_timestamp(value, getattr(info, "field_name", "timestamp"))

    @model_validator(mode="after")
    def validate_lease_window(self) -> "RunLease":
        if self.heartbeat_at < self.acquired_at:
            raise ValueError("运行租约心跳时间不能早于认领时间")
        if self.expires_at < self.heartbeat_at:
            raise ValueError("运行租约过期时间不能早于心跳时间")
        return self


class StoredMessage(ImmutableModel):
    """带有会话内顺序及运行归属的持久化消息记录。"""

    session_id: UUID = Field(description="所属会话标识")
    run_id: UUID = Field(description="生成该消息的运行任务标识")
    sequence: int = Field(gt=0, strict=True, description="会话内单调递增的消息序号")
    message: Message = Field(description="标准化且不可变的消息内容")




class ToolApprovalStatus(StrEnum):
    """持久化审批请求的生命周期状态。"""

    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"


class ToolInvocationStatus(StrEnum):
    """单次工具调用的持久化执行阶段。"""

    PREPARED = "prepared"  # 已记录调用请求，但尚未进入处理函数。
    EXECUTING = "executing"  # 已越过执行边界，崩溃后结果可能未知。
    NOT_EXECUTED = "not_executed"  # 人工确认没有产生副作用，可在恢复时首次执行。
    SUCCEEDED = "succeeded"  # 成功结果和 tool 消息已原子持久化。
    FAILED = "failed"  # 失败结果和 tool 消息已原子持久化。


def _tool_arguments_sha256(call: ToolCall) -> str:
    """对规范化 JSON 参数计算摘要，恢复时用于校验调用内容未被替换。"""
    arguments = call.model_dump(mode="json")["arguments"]
    payload = json.dumps(
        arguments,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


class ToolInvocationDraft(ImmutableModel):
    """与 assistant 工具调用消息一起创建的待执行记录。"""

    tool_call_id: UUID = Field(description="Forge 内部工具调用标识")
    assistant_message_id: UUID = Field(description="包含该调用的 assistant 消息标识")
    call_index: int = Field(ge=0, strict=True, description="该调用在 assistant 消息中的顺序")
    name: str = Field(min_length=1, max_length=256, description="工具注册名称")
    arguments_sha256: str = Field(
        min_length=64,
        max_length=64,
        pattern=r"^[0-9a-f]{64}$",
        description="规范化工具参数的 SHA-256 摘要",
    )
    replay_safe: bool = Field(
        strict=True,
        description="工具实现是否明确保证在结果未知时可以安全重放",
    )
    created_at: datetime = Field(
        default_factory=lambda: datetime.now(UTC),
        description="调用记录创建时间",
    )

    @field_validator("created_at")
    @classmethod
    def normalize_created_at(cls, value: datetime) -> datetime:
        return normalize_utc_timestamp(value, "created_at")

    @classmethod
    def from_call(
        cls,
        call: ToolCall,
        *,
        assistant_message_id: UUID,
        call_index: int,
        replay_safe: bool,
        created_at: datetime | None = None,
    ) -> "ToolInvocationDraft":
        """从已校验的 ToolCall 创建带参数摘要的持久化草稿。"""
        if not isinstance(call, ToolCall):
            raise TypeError("call 必须是 ToolCall 实例")
        return cls(
            tool_call_id=call.id,
            assistant_message_id=assistant_message_id,
            call_index=call_index,
            name=call.name,
            arguments_sha256=_tool_arguments_sha256(call),
            replay_safe=replay_safe,
            created_at=created_at or datetime.now(UTC),
        )


class ToolInvocationResultDraft(ImmutableModel):
    """待与 tool 消息、运行状态和完成事件原子提交的工具结果。"""

    tool_call_id: UUID = Field(description="对应的 Forge 内部工具调用标识")
    result_message_id: UUID = Field(description="本次结果对应的 tool 消息标识")
    result: ToolResult = Field(description="规范化的成功或失败结果")
    finished_at: datetime = Field(
        default_factory=lambda: datetime.now(UTC),
        description="工具结果完成并准备持久化的时间",
    )

    @field_validator("finished_at")
    @classmethod
    def normalize_finished_at(cls, value: datetime) -> datetime:
        return normalize_utc_timestamp(value, "finished_at")


class StoredToolInvocation(ImmutableModel):
    """带有执行阶段和最终结果的持久化工具调用记录。"""

    run_id: UUID = Field(description="所属运行标识")
    tool_call_id: UUID = Field(description="Forge 内部工具调用标识")
    assistant_message_id: UUID = Field(description="包含该调用的 assistant 消息标识")
    call_index: int = Field(ge=0, strict=True, description="该调用在 assistant 消息中的顺序")
    name: str = Field(min_length=1, max_length=256, description="工具注册名称")
    arguments_sha256: str = Field(
        min_length=64,
        max_length=64,
        pattern=r"^[0-9a-f]{64}$",
        description="规范化参数的 SHA-256 摘要",
    )
    replay_safe: bool = Field(strict=True, description="结果未知时是否允许安全重放")
    status: ToolInvocationStatus = Field(description="持久化执行阶段")
    created_at: datetime = Field(description="调用记录创建时间")
    started_at: datetime | None = Field(default=None, description="进入工具处理函数前的持久化时间")
    finished_at: datetime | None = Field(default=None, description="结果持久化时间")
    result_message_id: UUID | None = Field(default=None, description="已持久化 tool 消息标识")
    result: ToolResult | None = Field(default=None, description="已持久化的规范化工具结果")

    @field_validator("created_at", "started_at", "finished_at")
    @classmethod
    def normalize_timestamps(
        cls,
        value: datetime | None,
        info: object,
    ) -> datetime | None:
        """校验持久化时间戳并统一转换为 UTC。"""
        if value is None:
            return None
        field_name = getattr(info, "field_name", "timestamp")
        return normalize_utc_timestamp(value, field_name)

    @model_validator(mode="after")
    def validate_lifecycle(self) -> "StoredToolInvocation":
        """确保执行阶段与开始时间、完成时间和结果内容一致。"""
        if self.started_at is not None and self.started_at < self.created_at:
            raise ValueError("started_at 不能早于 created_at")
        if self.finished_at is not None:
            if self.finished_at < self.created_at:
                raise ValueError("finished_at 不能早于 created_at")
            if self.started_at is not None and self.finished_at < self.started_at:
                raise ValueError("finished_at 不能早于 started_at")

        if self.status == ToolInvocationStatus.PREPARED:
            if any(
                value is not None
                for value in (
                    self.started_at,
                    self.finished_at,
                    self.result_message_id,
                    self.result,
                )
            ):
                raise ValueError("prepared 调用不能包含执行时间或结果")
        elif self.status == ToolInvocationStatus.EXECUTING:
            if self.started_at is None:
                raise ValueError("executing 调用必须包含 started_at")
            if any(
                value is not None
                for value in (self.finished_at, self.result_message_id, self.result)
            ):
                raise ValueError("executing 调用不能包含完成时间或结果")
        elif self.status == ToolInvocationStatus.NOT_EXECUTED:
            if self.replay_safe:
                raise ValueError("replay_safe 调用不需要人工确认 not_executed")
            if self.started_at is None or self.finished_at is None:
                raise ValueError("not_executed 调用必须包含开始时间和人工核对时间")
            if self.result_message_id is not None or self.result is not None:
                raise ValueError("not_executed 调用不能包含工具结果")
        elif self.status == ToolInvocationStatus.SUCCEEDED:
            if (
                self.started_at is None
                or self.finished_at is None
                or self.result_message_id is None
                or self.result is None
            ):
                raise ValueError("succeeded 调用必须包含开始时间、完成时间、结果消息和结果")
            if self.result.error is not None:
                raise ValueError("succeeded 调用不能包含错误结果")
        elif self.status == ToolInvocationStatus.FAILED:
            if self.finished_at is None or self.result_message_id is None or self.result is None:
                raise ValueError("failed 调用必须包含完成时间、结果消息和结果")
            if self.result.error is None:
                raise ValueError("failed 调用必须包含结构化错误结果")
        return self


class ToolApprovalDraft(ImmutableModel):
    """与 waiting_for_approval 状态和审批事件原子创建的请求。"""

    approval_id: UUID = Field(default_factory=uuid4, description="审批请求唯一标识")
    binding: PermissionRequestBinding = Field(description="绑定运行、调用、参数和策略的审批指纹")
    created_at: datetime = Field(
        default_factory=lambda: datetime.now(UTC),
        description="审批请求创建时间",
    )

    @field_validator("created_at")
    @classmethod
    def normalize_created_at(cls, value: datetime) -> datetime:
        """将审批请求创建时间统一为 UTC。"""
        return normalize_utc_timestamp(value, "created_at")


class ToolApprovalResolutionDraft(ImmutableModel):
    """待与运行状态和审批事件原子提交的一次性审批决策。"""

    approval_id: UUID = Field(description="审批请求唯一标识")
    outcome: ToolApprovalOutcome = Field(description="批准或拒绝")
    reviewer_id: str = Field(
        min_length=1,
        max_length=128,
        description="已认证的审批操作者标识",
    )
    resolved_at: datetime = Field(
        default_factory=lambda: datetime.now(UTC),
        description="审批决策时间",
    )

    @field_validator("reviewer_id")
    @classmethod
    def validate_reviewer_id(cls, value: str) -> str:
        """审批人标识必须是规范化的非空文本。"""
        return validate_trimmed_name(value, "reviewer_id")

    @field_validator("resolved_at")
    @classmethod
    def normalize_resolved_at(cls, value: datetime) -> datetime:
        """将审批决策时间统一为 UTC。"""
        return normalize_utc_timestamp(value, "resolved_at")


class StoredToolApproval(ImmutableModel):
    """SQLite 中持久化的一次审批请求及其不可变决策记录。"""

    approval_id: UUID = Field(description="审批请求唯一标识")
    binding: PermissionRequestBinding = Field(description="不可变的审批请求绑定")
    status: ToolApprovalStatus = Field(description="审批请求当前状态")
    created_at: datetime = Field(description="审批请求创建时间")
    resolved_at: datetime | None = Field(default=None, description="审批决策时间")
    reviewer_id: str | None = Field(
        default=None,
        min_length=1,
        max_length=128,
        description="已认证的审批操作者标识",
    )
    consumed_at: datetime | None = Field(default=None, description="审批凭据首次越过执行边界的时间")

    @field_validator("reviewer_id")
    @classmethod
    def validate_optional_reviewer_id(cls, value: str | None) -> str | None:
        """已决策审批必须引用规范化的操作者标识。"""
        if value is None:
            return None
        return validate_trimmed_name(value, "reviewer_id")

    @field_validator("created_at", "resolved_at", "consumed_at")
    @classmethod
    def normalize_timestamps(
        cls,
        value: datetime | None,
        info: object,
    ) -> datetime | None:
        """校验时间戳并统一为 UTC。"""
        if value is None:
            return None
        return normalize_utc_timestamp(value, getattr(info, "field_name", "timestamp"))

    @model_validator(mode="after")
    def validate_lifecycle(self) -> "StoredToolApproval":
        """确保待审批与已决策记录的时间和审批人字段一致。"""
        if self.resolved_at is not None and self.resolved_at < self.created_at:
            raise ValueError("resolved_at 不能早于 created_at")
        if self.status == ToolApprovalStatus.PENDING:
            if self.resolved_at is not None or self.reviewer_id is not None:
                raise ValueError("pending 审批不能包含决策时间或审批人")
        elif self.resolved_at is None or self.reviewer_id is None:
            raise ValueError("已决策审批必须包含 resolved_at 和 reviewer_id")
        if self.consumed_at is not None:
            if self.status != ToolApprovalStatus.APPROVED:
                raise ValueError("只有已批准的审批凭据才能被消费")
            if self.resolved_at is None or self.consumed_at < self.resolved_at:
                raise ValueError("consumed_at 不能早于 resolved_at")
        return self


class WorkspaceChangeReviewRecord(ImmutableModel):
    """绑定到一次工具调用的不可变审查快照账本记录。"""

    review_id: UUID = Field(description="审查记录唯一标识")
    run_id: UUID = Field(description="生成该审查的运行任务")
    tool_call_id: UUID = Field(description="生成该审查的工具调用")
    workspace_id: UUID = Field(description="被审查的工作区")
    snapshot_sha256: str = Field(
        min_length=64,
        max_length=64,
        pattern=r"^[0-9a-f]{64}$",
        description="规范化审查快照摘要",
    )
    verification_ready: bool = Field(strict=True, description="原审查是否具备完整验证证据")
    review_json: str = Field(min_length=1, description="完整的结构化审查快照 JSON")
    recorded_at: datetime = Field(description="账本记录时间")

    @field_validator("recorded_at")
    @classmethod
    def normalize_recorded_at(cls, value: datetime) -> datetime:
        return normalize_utc_timestamp(value, "recorded_at")

    @model_validator(mode="after")
    def validate_review_payload(self) -> "WorkspaceChangeReviewRecord":
        """确保 JSON 载荷中的身份和摘要与账本列一致。"""
        try:
            payload = json.loads(self.review_json)
        except (TypeError, json.JSONDecodeError) as error:
            raise ValueError("review_json 必须是有效 JSON") from error
        if not isinstance(payload, dict):
            raise ValueError("review_json 顶层必须是对象")
        expected = {
            "review_id": str(self.review_id),
            "workspace_id": str(self.workspace_id),
            "snapshot_sha256": self.snapshot_sha256,
            "verification_ready": self.verification_ready,
        }
        if any(payload.get(key) != value for key, value in expected.items()):
            raise ValueError("review_json 中的身份、摘要或完整性标志与账本记录不一致")

        # 审查摘要必须覆盖载荷中的全部证据字段，而不只是数据库的索引列。
        digest_payload = {
            key: value
            for key, value in payload.items()
            if key not in {"review_id", "reviewed_at", "snapshot_sha256"}
        }
        encoded = json.dumps(
            digest_payload,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        ).encode("utf-8")
        if hashlib.sha256(encoded).hexdigest() != self.snapshot_sha256:
            raise ValueError("review_json 内容与 snapshot_sha256 不匹配")

        reviewed_at = payload.get("reviewed_at")
        if not isinstance(reviewed_at, str):
            raise ValueError("review_json 必须包含 reviewed_at 时间戳")
        try:
            payload_timestamp = normalize_utc_timestamp(
                datetime.fromisoformat(reviewed_at),
                "reviewed_at",
            )
        except (TypeError, ValueError) as error:
            raise ValueError("review_json 的 reviewed_at 必须是有效时区时间") from error
        if payload_timestamp != self.recorded_at:
            raise ValueError("review_json 的 reviewed_at 与账本记录时间不一致")
        return self


class WorkspaceChangeReviewVerificationRecord(ImmutableModel):
    """绑定到一次验证工具调用的不可变验证结果账本记录。"""

    verification_id: UUID = Field(description="验证记录唯一标识")
    review_id: UUID = Field(description="被验证的原始审查记录")
    run_id: UUID = Field(description="执行验证的运行任务")
    tool_call_id: UUID = Field(description="执行验证的工具调用")
    workspace_id: UUID = Field(description="被验证的工作区")
    expected_snapshot_sha256: str = Field(
        min_length=64,
        max_length=64,
        pattern=r"^[0-9a-f]{64}$",
        description="原始审查快照摘要",
    )
    actual_snapshot_sha256: str | None = Field(
        default=None,
        pattern=r"^[0-9a-f]{64}$",
        description="重新审查得到的当前快照摘要",
    )
    verifiable: bool = Field(strict=True, description="两侧证据是否都完整")
    matches: bool | None = Field(default=None, description="当前快照是否匹配原始快照")
    reason: str | None = Field(default=None, description="无法验证或不匹配的原因代码")
    verification_json: str = Field(min_length=1, description="完整的结构化验证结果 JSON")
    recorded_at: datetime = Field(description="账本记录时间")

    @field_validator("recorded_at")
    @classmethod
    def normalize_recorded_at(cls, value: datetime) -> datetime:
        return normalize_utc_timestamp(value, "recorded_at")

    @model_validator(mode="after")
    def validate_verification_payload(self) -> "WorkspaceChangeReviewVerificationRecord":
        """确保验证结果的 JSON 与关系字段一致。"""
        if self.verifiable != (self.matches is not None):
            raise ValueError("matches 必须且只能在 verifiable=true 时提供")
        if self.verifiable and self.actual_snapshot_sha256 is None:
            raise ValueError("可验证结果必须包含 actual_snapshot_sha256")
        if self.matches is True and (
            self.actual_snapshot_sha256 != self.expected_snapshot_sha256
        ):
            raise ValueError("matches=true 时两个快照摘要必须一致")
        if self.matches is False and (
            self.actual_snapshot_sha256 == self.expected_snapshot_sha256
        ):
            raise ValueError("matches=false 时两个快照摘要不能一致")
        if (
            self.reason == "original_review_not_verifiable"
            and self.actual_snapshot_sha256 is not None
        ):
            raise ValueError("原始审查证据不完整时不能声称已取得当前摘要")
        if (
            self.reason == "current_review_not_verifiable"
            and self.actual_snapshot_sha256 is None
        ):
            raise ValueError("当前审查证据不完整时必须保留实际审查摘要")
        try:
            payload = json.loads(self.verification_json)
        except (TypeError, json.JSONDecodeError) as error:
            raise ValueError("verification_json 必须是有效 JSON") from error
        if not isinstance(payload, dict):
            raise ValueError("verification_json 顶层必须是对象")
        expected = {
            "verification_id": str(self.verification_id),
            "review_id": str(self.review_id),
            "workspace_id": str(self.workspace_id),
            "expected_snapshot_sha256": self.expected_snapshot_sha256,
            "actual_snapshot_sha256": self.actual_snapshot_sha256,
            "verifiable": self.verifiable,
            "matches": self.matches,
            "reason": self.reason,
        }
        if any(payload.get(key) != value for key, value in expected.items()):
            raise ValueError("verification_json 与账本关系字段不一致")
        if self.matches is True and self.reason is not None:
            raise ValueError("匹配成功时不能提供失败原因")
        if self.matches is False and self.reason != "workspace_changed":
            raise ValueError("快照不匹配时必须标记 workspace_changed")
        if not self.verifiable and self.reason not in {
            "original_review_not_verifiable",
            "current_review_not_verifiable",
        }:
            raise ValueError("证据不完整时必须说明原因")
        return self


class WorkspaceRegistrationRecord(ImmutableModel):
    """按安全主体持久化的工作区登记；注销只记录时间，不删除历史身份。"""

    workspace_id: UUID = Field(description="工作区唯一标识")
    owner_id: str = Field(min_length=1, max_length=128, description="可信认证主体标识")
    name: str = Field(min_length=1, max_length=128, description="工作区显示名称")
    root_path: str = Field(min_length=1, max_length=4096, description="登记时的规范绝对根路径")
    root_device: int = Field(ge=0, strict=True, description="登记时根目录设备标识")
    root_inode: int = Field(ge=0, strict=True, description="登记时根目录 inode 标识")
    registered_at: datetime = Field(description="工作区登记时间")
    unregistered_at: datetime | None = Field(
        default=None,
        description="注销时间；为空表示当前仍有效",
    )

    @field_validator("owner_id", "name")
    @classmethod
    def validate_names(cls, value: str, info: object) -> str:
        """拒绝空白和首尾空格，保持身份与工作区名称的稳定表示。"""
        field_name = getattr(info, "field_name", "name")
        validate_trimmed_name(value, field_name)
        if any(ord(character) < 32 or ord(character) == 127 for character in value):
            raise ValueError(f"{field_name} 不能包含控制字符")
        return value

    @field_validator("root_path")
    @classmethod
    def validate_root_path(cls, value: str) -> str:
        """拒绝空路径和 NUL；根路径由 WorkspaceRegistry 预先规范化。"""
        if not value.strip() or "\\x00" in value:
            raise ValueError("root_path 必须是非空且不含 NUL 的路径")
        if not Path(value).is_absolute():
            raise ValueError("root_path 必须是绝对路径")
        return value

    @field_validator("registered_at", "unregistered_at")
    @classmethod
    def normalize_timestamps(cls, value: datetime | None, info: object) -> datetime | None:
        if value is None:
            return None
        return normalize_utc_timestamp(value, getattr(info, "field_name", "timestamp"))

    @model_validator(mode="after")
    def validate_registration_window(self) -> "WorkspaceRegistrationRecord":
        """注销时间只能晚于或等于原始登记时间。"""
        if self.unregistered_at is not None and self.unregistered_at < self.registered_at:
            raise ValueError("unregistered_at 不能早于 registered_at")
        return self


class WorkspacePatchTransactionStatus(StrEnum):
    """持久化多文件补丁事务的恢复状态。"""

    PREPARED = "prepared"
    RECOVERY_REQUIRED = "recovery_required"
    COMMITTED = "committed"
    ROLLED_BACK = "rolled_back"


class WorkspacePatchTransactionItem(ImmutableModel):
    """单个补丁文件的恢复数据；原始和目标字节只保存在 SQLite 中。"""

    transaction_id: UUID = Field(description="所属补丁事务标识")
    ordinal: int = Field(ge=0, strict=True, description="事务内稳定的文件顺序")
    path: str = Field(min_length=1, max_length=4096, description="工作区相对路径")
    original_sha256: str = Field(
        pattern=r"^[0-9a-f]{64}$",
        description="修改前文件内容摘要",
    )
    new_sha256: str = Field(
        pattern=r"^[0-9a-f]{64}$",
        description="修改后文件内容摘要",
    )
    original_content: bytes = Field(repr=False, description="用于回滚的原始文件字节")
    new_content: bytes = Field(repr=False, description="用于恢复提交的目标文件字节")
    additions: int = Field(ge=0, strict=True, description="新增行数")
    deletions: int = Field(ge=0, strict=True, description="删除行数")
    hunks: int = Field(ge=1, strict=True, description="应用的补丁块数量")

    @model_validator(mode="after")
    def validate_content_digests(self) -> "WorkspacePatchTransactionItem":
        """在仓储边界重新验证 BLOB 与摘要的绑定。"""
        if hashlib.sha256(self.original_content).hexdigest() != self.original_sha256:
            raise ValueError("original_content 与 original_sha256 不一致")
        if hashlib.sha256(self.new_content).hexdigest() != self.new_sha256:
            raise ValueError("new_content 与 new_sha256 不一致")
        if self.original_sha256 == self.new_sha256:
            raise ValueError("多文件补丁事务不能包含未发生内容变化的文件")
        if self.additions == 0 and self.deletions == 0:
            raise ValueError("补丁事务必须包含实际行修改")
        return self


class WorkspacePatchTransactionRecord(ImmutableModel):
    """事务级恢复日志元数据；终态记录保留摘要但不保留文件内容。"""

    transaction_id: UUID = Field(description="事务唯一标识")
    owner_id: str = Field(min_length=1, max_length=128, description="可信主体标识")
    workspace_id: UUID = Field(description="所属工作区标识")
    status: WorkspacePatchTransactionStatus = Field(description="当前恢复状态")
    item_count: int = Field(ge=2, le=16, strict=True, description="事务文件数量")
    total_bytes: int = Field(ge=1, le=16 * 1_048_576, strict=True, description="恢复数据总字节数")
    manifest_sha256: str = Field(
        pattern=r"^[0-9a-f]{64}$",
        description="规范化事务清单摘要",
    )
    created_at: datetime = Field(description="事务日志创建时间")
    completed_at: datetime | None = Field(default=None, description="事务完成时间")
    error_code: str | None = Field(
        default=None,
        min_length=1,
        max_length=64,
        description="需要恢复时记录的稳定错误代码",
    )

    @field_validator("owner_id")
    @classmethod
    def validate_owner_id(cls, value: str) -> str:
        """主体标识必须是可信解析器提供的规范文本。"""
        validate_trimmed_name(value, "owner_id")
        if any(ord(character) < 32 or ord(character) == 127 for character in value):
            raise ValueError("owner_id 不能包含控制字符")
        return value

    @field_validator("created_at", "completed_at")
    @classmethod
    def normalize_timestamps(cls, value: datetime | None, info: object) -> datetime | None:
        """将事务时间戳统一为 UTC。"""
        if value is None:
            return None
        return normalize_utc_timestamp(value, getattr(info, "field_name", "timestamp"))

    @model_validator(mode="after")
    def validate_transaction_lifecycle(self) -> "WorkspacePatchTransactionRecord":
        """活动事务不能有完成时间，终态事务必须有完成时间。"""
        active = self.status in {
            WorkspacePatchTransactionStatus.PREPARED,
            WorkspacePatchTransactionStatus.RECOVERY_REQUIRED,
        }
        if active and self.completed_at is not None:
            raise ValueError("活动补丁事务不能包含 completed_at")
        if not active and self.completed_at is None:
            raise ValueError("已完成补丁事务必须包含 completed_at")
        return self


def _workspace_patch_manifest_sha256(
    transaction_id: UUID,
    workspace_id: UUID,
    items: tuple[WorkspacePatchTransactionItem, ...],
) -> str:
    """计算不包含文件正文的规范化事务清单摘要。"""
    payload = {
        "transaction_id": str(transaction_id),
        "workspace_id": str(workspace_id),
        "items": [
            {
                "ordinal": item.ordinal,
                "path": item.path,
                "original_sha256": item.original_sha256,
                "new_sha256": item.new_sha256,
                "additions": item.additions,
                "deletions": item.deletions,
                "hunks": item.hunks,
            }
            for item in items
        ],
    }
    encoded = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


class WorkspacePatchTransactionConflictError(RuntimeStoreError):
    """补丁事务日志、工作区绑定或文件清单发生冲突。"""


class SQLiteRuntimeStore:
    """将 RunState、会话消息和 RuntimeEvent 写入同一个 SQLite 事务。

    本仓储复用 SQLiteEventStore 的连接和写事务，因此 commit_run_update 可以
    原子提交运行状态、消息、RuntimeEvent 与 Outbox。仓储不拥有 EventStore，
    调用方负责在所有仓储使用完毕后关闭 EventStore。
    """

    # 独立于 EventStore 的迁移版本，运行仓储结构变化时递增。
    _SCHEMA_VERSION = 8
    # 消息分页上限，避免一次查询加载过多会话历史。
    _MAX_MESSAGE_PAGE_SIZE = 1000

    def __init__(self, event_store: SQLiteEventStore) -> None:
        if not isinstance(event_store, SQLiteEventStore):
            raise TypeError("event_store 必须是 SQLiteEventStore 实例")
        self._event_store = event_store
        self._migrate()

    def _migrate(self) -> None:
        """创建运行状态和会话消息表；迁移版本独立于事件表。"""
        with self._event_store.transaction() as connection:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS runtime_store_schema_migrations (
                    version INTEGER PRIMARY KEY,
                    applied_at TEXT NOT NULL
                )
                """
            )
            row = connection.execute(
                """
                SELECT COALESCE(MAX(version), 0) AS version
                FROM runtime_store_schema_migrations
                """
            ).fetchone()
            current_version = int(row["version"])

            if current_version > self._SCHEMA_VERSION:
                raise RuntimeStoreError(
                    "运行仓储数据库版本高于当前代码支持的版本"
                )

            if current_version < 1:
                connection.execute(
                    """
                    CREATE TABLE runtime_runs (
                        run_id TEXT PRIMARY KEY,
                        session_id TEXT NOT NULL,
                        revision INTEGER NOT NULL CHECK (revision >= 0),
                        status TEXT NOT NULL,
                        payload_json TEXT NOT NULL
                    )
                    """
                )
                connection.execute(
                    """
                    CREATE INDEX idx_runtime_runs_session
                    ON runtime_runs (session_id, status)
                    """
                )
                connection.execute(
                    """
                    CREATE TABLE session_messages (
                        session_id TEXT NOT NULL,
                        sequence INTEGER NOT NULL CHECK (sequence > 0),
                        message_id TEXT NOT NULL UNIQUE,
                        run_id TEXT NOT NULL,
                        created_at TEXT NOT NULL,
                        payload_json TEXT NOT NULL,
                        PRIMARY KEY (session_id, sequence),
                        FOREIGN KEY (run_id)
                            REFERENCES runtime_runs (run_id)
                            ON DELETE RESTRICT
                    )
                    """
                )
                connection.execute(
                    """
                    CREATE INDEX idx_session_messages_run
                    ON session_messages (run_id, sequence)
                    """
                )
                connection.execute(
                    """
                    INSERT INTO runtime_store_schema_migrations (version, applied_at)
                    VALUES (1, ?)
                    """,
                    (datetime.now(UTC).isoformat(),),
                )
                current_version = 1

            if current_version < 2:
                connection.execute(
                    """
                    CREATE TABLE tool_invocations (
                        run_id TEXT NOT NULL,
                        tool_call_id TEXT NOT NULL,
                        assistant_message_id TEXT NOT NULL,
                        call_index INTEGER NOT NULL CHECK (call_index >= 0),
                        name TEXT NOT NULL,
                        arguments_sha256 TEXT NOT NULL CHECK (length(arguments_sha256) = 64),
                        replay_safe INTEGER NOT NULL CHECK (replay_safe IN (0, 1)),
                        status TEXT NOT NULL CHECK (
                            status IN ('prepared', 'executing', 'succeeded', 'failed')
                        ),
                        created_at TEXT NOT NULL,
                        started_at TEXT,
                        finished_at TEXT,
                        result_message_id TEXT,
                        result_json TEXT,
                        PRIMARY KEY (run_id, tool_call_id),
                        UNIQUE (run_id, assistant_message_id, call_index),
                        FOREIGN KEY (run_id)
                            REFERENCES runtime_runs (run_id)
                            ON DELETE RESTRICT,
                        FOREIGN KEY (assistant_message_id)
                            REFERENCES session_messages (message_id)
                            ON DELETE RESTRICT,
                        FOREIGN KEY (result_message_id)
                            REFERENCES session_messages (message_id)
                            ON DELETE RESTRICT,
                        CHECK (
                            (status = 'prepared' AND started_at IS NULL
                             AND finished_at IS NULL AND result_message_id IS NULL
                             AND result_json IS NULL)
                            OR
                            (status = 'executing' AND started_at IS NOT NULL
                             AND finished_at IS NULL AND result_message_id IS NULL
                             AND result_json IS NULL)
                            OR
                            (status = 'succeeded' AND started_at IS NOT NULL
                             AND finished_at IS NOT NULL AND result_message_id IS NOT NULL
                             AND result_json IS NOT NULL)
                            OR
                            (status = 'failed' AND finished_at IS NOT NULL
                             AND result_message_id IS NOT NULL AND result_json IS NOT NULL)
                        )
                    )
                    """
                )
                connection.execute(
                    """
                    CREATE INDEX idx_tool_invocations_run_status
                    ON tool_invocations (run_id, status, created_at)
                    """
                )
                connection.execute(
                    """
                    INSERT INTO runtime_store_schema_migrations (version, applied_at)
                    VALUES (2, ?)
                    """,
                    (datetime.now(UTC).isoformat(),),
                )
                current_version = 2

            if current_version < 3:
                connection.execute(
                    """
                    CREATE TABLE runtime_workers (
                        worker_id TEXT PRIMARY KEY,
                        lease_token TEXT NOT NULL,
                        registered_at TEXT NOT NULL,
                        heartbeat_at TEXT NOT NULL,
                        lease_expires_at TEXT NOT NULL
                    )
                    """
                )
                connection.execute(
                    """
                    CREATE INDEX idx_runtime_workers_expiry
                    ON runtime_workers (lease_expires_at)
                    """
                )
                connection.execute(
                    """
                    CREATE TABLE runtime_run_leases (
                        run_id TEXT PRIMARY KEY,
                        worker_id TEXT NOT NULL,
                        worker_lease_token TEXT NOT NULL,
                        lease_token TEXT NOT NULL,
                        generation INTEGER NOT NULL CHECK (generation > 0),
                        acquired_at TEXT NOT NULL,
                        heartbeat_at TEXT NOT NULL,
                        lease_expires_at TEXT NOT NULL,
                        FOREIGN KEY (run_id)
                            REFERENCES runtime_runs (run_id)
                            ON DELETE RESTRICT,
                        FOREIGN KEY (worker_id)
                            REFERENCES runtime_workers (worker_id)
                            ON DELETE RESTRICT
                    )
                    """
                )
                connection.execute(
                    """
                    CREATE INDEX idx_runtime_run_leases_expiry
                    ON runtime_run_leases (lease_expires_at, worker_id)
                    """
                )
                connection.execute(
                    """
                    INSERT INTO runtime_store_schema_migrations (version, applied_at)
                    VALUES (3, ?)
                    """,
                    (datetime.now(UTC).isoformat(),),
                )
                current_version = 3

            if current_version < 4:
                # SQLite 不能直接修改 CHECK 约束；重建调用表并复制已有执行账本。
                connection.execute(
                    "ALTER TABLE tool_invocations RENAME TO tool_invocations_v3"
                )
                connection.execute(
                    """
                    CREATE TABLE tool_invocations (
                        run_id TEXT NOT NULL,
                        tool_call_id TEXT NOT NULL,
                        assistant_message_id TEXT NOT NULL,
                        call_index INTEGER NOT NULL CHECK (call_index >= 0),
                        name TEXT NOT NULL,
                        arguments_sha256 TEXT NOT NULL CHECK (length(arguments_sha256) = 64),
                        replay_safe INTEGER NOT NULL CHECK (replay_safe IN (0, 1)),
                        status TEXT NOT NULL CHECK (
                            status IN (
                                'prepared', 'executing', 'not_executed', 'succeeded', 'failed'
                            )
                        ),
                        created_at TEXT NOT NULL,
                        started_at TEXT,
                        finished_at TEXT,
                        result_message_id TEXT,
                        result_json TEXT,
                        PRIMARY KEY (run_id, tool_call_id),
                        UNIQUE (run_id, assistant_message_id, call_index),
                        FOREIGN KEY (run_id)
                            REFERENCES runtime_runs (run_id)
                            ON DELETE RESTRICT,
                        FOREIGN KEY (assistant_message_id)
                            REFERENCES session_messages (message_id)
                            ON DELETE RESTRICT,
                        FOREIGN KEY (result_message_id)
                            REFERENCES session_messages (message_id)
                            ON DELETE RESTRICT,
                        CHECK (
                            (status = 'prepared' AND started_at IS NULL
                             AND finished_at IS NULL AND result_message_id IS NULL
                             AND result_json IS NULL)
                            OR
                            (status = 'executing' AND started_at IS NOT NULL
                             AND finished_at IS NULL AND result_message_id IS NULL
                             AND result_json IS NULL)
                            OR
                            (status = 'not_executed' AND replay_safe = 0
                             AND started_at IS NOT NULL AND finished_at IS NOT NULL
                             AND result_message_id IS NULL AND result_json IS NULL)
                            OR
                            (status = 'succeeded' AND started_at IS NOT NULL
                             AND finished_at IS NOT NULL AND result_message_id IS NOT NULL
                             AND result_json IS NOT NULL)
                            OR
                            (status = 'failed' AND finished_at IS NOT NULL
                             AND result_message_id IS NOT NULL AND result_json IS NOT NULL)
                        )
                    )
                    """
                )
                connection.execute(
                    """
                    INSERT INTO tool_invocations (
                        run_id, tool_call_id, assistant_message_id, call_index, name,
                        arguments_sha256, replay_safe, status, created_at, started_at,
                        finished_at, result_message_id, result_json
                    )
                    SELECT
                        run_id, tool_call_id, assistant_message_id, call_index, name,
                        arguments_sha256, replay_safe, status, created_at, started_at,
                        finished_at, result_message_id, result_json
                    FROM tool_invocations_v3
                    """
                )
                connection.execute("DROP TABLE tool_invocations_v3")
                connection.execute(
                    """
                    CREATE INDEX idx_tool_invocations_run_status
                    ON tool_invocations (run_id, status, created_at)
                    """
                )
                connection.execute(
                    """
                    INSERT INTO runtime_store_schema_migrations (version, applied_at)
                    VALUES (4, ?)
                    """,
                    (datetime.now(UTC).isoformat(),),
                )


            if current_version < 5:
                connection.execute(
                    """
                    CREATE TABLE tool_approvals (
                        approval_id TEXT PRIMARY KEY,
                        run_id TEXT NOT NULL,
                        tool_call_id TEXT NOT NULL,
                        binding_json TEXT NOT NULL,
                        status TEXT NOT NULL CHECK (
                            status IN ('pending', 'approved', 'rejected')
                        ),
                        created_at TEXT NOT NULL,
                        resolved_at TEXT,
                        reviewer_id TEXT,
                        consumed_at TEXT,
                        UNIQUE (run_id, tool_call_id),
                        FOREIGN KEY (run_id, tool_call_id)
                            REFERENCES tool_invocations (run_id, tool_call_id)
                            ON DELETE RESTRICT,
                        CHECK (
                            (status = 'pending' AND resolved_at IS NULL
                             AND reviewer_id IS NULL)
                            OR
                            (status IN ('approved', 'rejected')
                             AND resolved_at IS NOT NULL AND reviewer_id IS NOT NULL)
                        ),
                        CHECK (
                            consumed_at IS NULL
                            OR (status = 'approved' AND resolved_at IS NOT NULL
                                AND consumed_at >= resolved_at)
                        )
                    )
                    """
                )
                connection.execute(
                    """
                    CREATE INDEX idx_tool_approvals_run_status
                    ON tool_approvals (run_id, status, created_at)
                    """
                )
                connection.execute(
                    """
                    INSERT INTO runtime_store_schema_migrations (version, applied_at)
                    VALUES (5, ?)
                    """,
                    (datetime.now(UTC).isoformat(),),
                )
                current_version = 5

            if current_version < 6:
                connection.execute(
                    """
                    CREATE TABLE workspace_change_reviews (
                        review_id TEXT PRIMARY KEY,
                        run_id TEXT NOT NULL,
                        tool_call_id TEXT NOT NULL,
                        workspace_id TEXT NOT NULL,
                        snapshot_sha256 TEXT NOT NULL
                            CHECK (
                                length(snapshot_sha256) = 64
                                AND snapshot_sha256 NOT GLOB '*[^0-9a-f]*'
                            ),
                        verification_ready INTEGER NOT NULL
                            CHECK (verification_ready IN (0, 1)),
                        review_json TEXT NOT NULL,
                        recorded_at TEXT NOT NULL,
                        UNIQUE (run_id, tool_call_id),
                        FOREIGN KEY (run_id, tool_call_id)
                            REFERENCES tool_invocations (run_id, tool_call_id)
                            ON DELETE RESTRICT
                    )
                    """
                )
                connection.execute(
                    """
                    CREATE INDEX idx_workspace_reviews_workspace
                    ON workspace_change_reviews (workspace_id, recorded_at, review_id)
                    """
                )
                connection.execute(
                    """
                    CREATE INDEX idx_workspace_reviews_run
                    ON workspace_change_reviews (run_id, recorded_at, review_id)
                    """
                )
                connection.execute(
                    """
                    CREATE TRIGGER workspace_change_reviews_no_update
                    BEFORE UPDATE ON workspace_change_reviews
                    BEGIN
                        SELECT RAISE(ABORT, 'workspace change review records are immutable');
                    END
                    """
                )
                connection.execute(
                    """
                    CREATE TRIGGER workspace_change_reviews_no_delete
                    BEFORE DELETE ON workspace_change_reviews
                    BEGIN
                        SELECT RAISE(ABORT, 'workspace change review records are immutable');
                    END
                    """
                )
                connection.execute(
                    """
                    CREATE TABLE workspace_change_review_verifications (
                        verification_id TEXT PRIMARY KEY,
                        review_id TEXT NOT NULL,
                        run_id TEXT NOT NULL,
                        tool_call_id TEXT NOT NULL,
                        workspace_id TEXT NOT NULL,
                        expected_snapshot_sha256 TEXT NOT NULL
                            CHECK (
                                length(expected_snapshot_sha256) = 64
                                AND expected_snapshot_sha256 NOT GLOB '*[^0-9a-f]*'
                            ),
                        actual_snapshot_sha256 TEXT
                            CHECK (
                                actual_snapshot_sha256 IS NULL
                                OR (
                                    length(actual_snapshot_sha256) = 64
                                    AND actual_snapshot_sha256 NOT GLOB '*[^0-9a-f]*'
                                )
                            ),
                        verifiable INTEGER NOT NULL CHECK (verifiable IN (0, 1)),
                        matches INTEGER CHECK (matches IS NULL OR matches IN (0, 1)),
                        reason TEXT,
                        verification_json TEXT NOT NULL,
                        recorded_at TEXT NOT NULL,
                        UNIQUE (run_id, tool_call_id),
                        FOREIGN KEY (review_id)
                            REFERENCES workspace_change_reviews (review_id)
                            ON DELETE RESTRICT,
                        FOREIGN KEY (run_id, tool_call_id)
                            REFERENCES tool_invocations (run_id, tool_call_id)
                            ON DELETE RESTRICT,
                        CHECK (
                            (verifiable = 1 AND matches IS NOT NULL)
                            OR (verifiable = 0 AND matches IS NULL)
                        ),
                        CHECK (
                            (matches = 1 AND reason IS NULL)
                            OR (matches = 0 AND reason = 'workspace_changed')
                            OR (
                                verifiable = 0
                                AND reason IN (
                                    'original_review_not_verifiable',
                                    'current_review_not_verifiable'
                                )
                            )
                        )
                    )
                    """
                )
                connection.execute(
                    """
                    CREATE INDEX idx_workspace_review_verifications_review
                    ON workspace_change_review_verifications
                        (review_id, recorded_at, verification_id)
                    """
                )
                connection.execute(
                    """
                    CREATE TRIGGER workspace_review_verifications_no_update
                    BEFORE UPDATE ON workspace_change_review_verifications
                    BEGIN
                        SELECT RAISE(ABORT, 'workspace review verification records are immutable');
                    END
                    """
                )
                connection.execute(
                    """
                    CREATE TRIGGER workspace_review_verifications_no_delete
                    BEFORE DELETE ON workspace_change_review_verifications
                    BEGIN
                        SELECT RAISE(ABORT, 'workspace review verification records are immutable');
                    END
                    """
                )
                connection.execute(
                    """
                    INSERT INTO runtime_store_schema_migrations (version, applied_at)
                    VALUES (6, ?)
                    """,
                    (datetime.now(UTC).isoformat(),),
                )

            if current_version < 7:
                connection.execute(
                    """
                    CREATE TABLE workspace_registrations (
                        workspace_id TEXT PRIMARY KEY,
                        owner_id TEXT NOT NULL,
                        name TEXT NOT NULL,
                        name_key TEXT NOT NULL,
                        root_path TEXT NOT NULL,
                        root_device INTEGER NOT NULL CHECK (root_device >= 0),
                        root_inode INTEGER NOT NULL CHECK (root_inode >= 0),
                        registered_at TEXT NOT NULL,
                        unregistered_at TEXT,
                        CHECK (
                            unregistered_at IS NULL
                            OR unregistered_at >= registered_at
                        )
                    )
                    """
                )
                connection.execute(
                    """
                    CREATE UNIQUE INDEX idx_workspace_registrations_owner_name_active
                    ON workspace_registrations (owner_id, name_key)
                    WHERE unregistered_at IS NULL
                    """
                )
                connection.execute(
                    """
                    CREATE UNIQUE INDEX idx_workspace_registrations_owner_root_active
                    ON workspace_registrations (owner_id, root_path)
                    WHERE unregistered_at IS NULL
                    """
                )
                connection.execute(
                    """
                    CREATE INDEX idx_workspace_registrations_owner_active
                    ON workspace_registrations (owner_id, registered_at, workspace_id)
                    WHERE unregistered_at IS NULL
                    """
                )
                connection.execute(
                    """
                    CREATE TRIGGER workspace_registrations_identity_immutable
                    BEFORE UPDATE OF
                        workspace_id, owner_id, name, name_key, root_path,
                        root_device, root_inode, registered_at
                    ON workspace_registrations
                    BEGIN
                        SELECT RAISE(ABORT, 'workspace registration identity is immutable');
                    END
                    """
                )
                connection.execute(
                    """
                    CREATE TRIGGER workspace_registrations_unregister_once
                    BEFORE UPDATE OF unregistered_at ON workspace_registrations
                    WHEN OLD.unregistered_at IS NOT NULL OR NEW.unregistered_at IS NULL
                    BEGIN
                        SELECT RAISE(ABORT, 'workspace registration can only be unregistered once');
                    END
                    """
                )
                connection.execute(
                    """
                    CREATE TRIGGER workspace_registrations_no_delete
                    BEFORE DELETE ON workspace_registrations
                    BEGIN
                        SELECT RAISE(ABORT, 'workspace registrations cannot be deleted');
                    END
                    """
                )
                connection.execute(
                    """
                    INSERT INTO runtime_store_schema_migrations (version, applied_at)
                    VALUES (7, ?)
                    """,
                    (datetime.now(UTC).isoformat(),),
                )
                current_version = 7

            if current_version < 8:
                connection.execute(
                    """
                    CREATE TABLE workspace_patch_transactions (
                        transaction_id TEXT PRIMARY KEY,
                        owner_id TEXT NOT NULL,
                        workspace_id TEXT NOT NULL,
                        status TEXT NOT NULL CHECK (
                            status IN (
                                'prepared', 'recovery_required', 'committed', 'rolled_back'
                            )
                        ),
                        item_count INTEGER NOT NULL CHECK (item_count BETWEEN 2 AND 16),
                        total_bytes INTEGER NOT NULL CHECK (
                            total_bytes BETWEEN 1 AND 16777216
                        ),
                        manifest_sha256 TEXT NOT NULL CHECK (
                            length(manifest_sha256) = 64
                            AND manifest_sha256 NOT GLOB '*[^0-9a-f]*'
                        ),
                        created_at TEXT NOT NULL,
                        completed_at TEXT,
                        error_code TEXT,
                        FOREIGN KEY (workspace_id)
                            REFERENCES workspace_registrations (workspace_id)
                            ON DELETE RESTRICT,
                        CHECK (
                            (status IN ('prepared', 'recovery_required')
                             AND completed_at IS NULL)
                            OR
                            (status IN ('committed', 'rolled_back')
                             AND completed_at IS NOT NULL)
                        )
                    )
                    """
                )
                connection.execute(
                    """
                    CREATE UNIQUE INDEX idx_workspace_patch_transactions_active
                    ON workspace_patch_transactions (owner_id, workspace_id)
                    WHERE status IN ('prepared', 'recovery_required')
                    """
                )
                connection.execute(
                    """
                    CREATE INDEX idx_workspace_patch_transactions_workspace
                    ON workspace_patch_transactions
                        (owner_id, workspace_id, created_at, transaction_id)
                    """
                )
                connection.execute(
                    """
                    CREATE TABLE workspace_patch_transaction_items (
                        transaction_id TEXT NOT NULL,
                        ordinal INTEGER NOT NULL CHECK (ordinal >= 0),
                        path TEXT NOT NULL,
                        original_sha256 TEXT NOT NULL CHECK (
                            length(original_sha256) = 64
                            AND original_sha256 NOT GLOB '*[^0-9a-f]*'
                        ),
                        new_sha256 TEXT NOT NULL CHECK (
                            length(new_sha256) = 64
                            AND new_sha256 NOT GLOB '*[^0-9a-f]*'
                        ),
                        original_content BLOB NOT NULL,
                        new_content BLOB NOT NULL,
                        additions INTEGER NOT NULL CHECK (additions >= 0),
                        deletions INTEGER NOT NULL CHECK (deletions >= 0),
                        hunks INTEGER NOT NULL CHECK (hunks >= 1),
                        PRIMARY KEY (transaction_id, ordinal),
                        UNIQUE (transaction_id, path),
                        FOREIGN KEY (transaction_id)
                            REFERENCES workspace_patch_transactions (transaction_id)
                            ON DELETE RESTRICT,
                        CHECK (original_sha256 <> new_sha256),
                        CHECK (additions + deletions > 0)
                    )
                    """
                )
                connection.execute(
                    """
                    CREATE TRIGGER workspace_patch_transactions_owner_active
                    BEFORE INSERT ON workspace_patch_transactions
                    WHEN NOT EXISTS (
                        SELECT 1 FROM workspace_registrations
                        WHERE workspace_id = NEW.workspace_id
                          AND owner_id = NEW.owner_id
                          AND unregistered_at IS NULL
                    )
                    BEGIN
                        SELECT RAISE(ABORT, 'patch transaction workspace owner is inactive');
                    END
                    """
                )
                connection.execute(
                    """
                    CREATE TRIGGER workspace_patch_transactions_identity_immutable
                    BEFORE UPDATE OF
                        transaction_id, owner_id, workspace_id, item_count,
                        total_bytes, manifest_sha256, created_at
                    ON workspace_patch_transactions
                    BEGIN
                        SELECT RAISE(ABORT, 'workspace patch transaction identity is immutable');
                    END
                    """
                )
                connection.execute(
                    """
                    CREATE TRIGGER workspace_patch_transactions_status_transition
                    BEFORE UPDATE OF status ON workspace_patch_transactions
                    WHEN NOT (
                        (OLD.status = 'prepared'
                         AND NEW.status IN ('recovery_required', 'committed', 'rolled_back'))
                        OR
                        (OLD.status = 'recovery_required'
                         AND NEW.status IN ('recovery_required', 'committed', 'rolled_back'))
                    )
                    BEGIN
                        SELECT RAISE(ABORT, 'invalid workspace patch transaction transition');
                    END
                    """
                )
                connection.execute(
                    """
                    CREATE TRIGGER workspace_patch_transactions_complete_items
                    BEFORE UPDATE OF status ON workspace_patch_transactions
                    WHEN NEW.status IN ('committed', 'rolled_back')
                      AND (
                          SELECT COUNT(*) FROM workspace_patch_transaction_items
                          WHERE transaction_id = OLD.transaction_id
                      ) <> OLD.item_count
                    BEGIN
                        SELECT RAISE(ABORT, 'workspace patch transaction item count is incomplete');
                    END
                    """
                )
                connection.execute(
                    """
                    CREATE TRIGGER workspace_patch_transactions_no_delete
                    BEFORE DELETE ON workspace_patch_transactions
                    BEGIN
                        SELECT RAISE(ABORT, 'workspace patch transaction history is immutable');
                    END
                    """
                )
                connection.execute(
                    """
                    CREATE TRIGGER workspace_patch_transaction_items_insert_prepared
                    BEFORE INSERT ON workspace_patch_transaction_items
                    WHEN NOT EXISTS (
                        SELECT 1 FROM workspace_patch_transactions
                        WHERE transaction_id = NEW.transaction_id
                          AND status = 'prepared'
                    )
                    BEGIN
                        SELECT RAISE(ABORT, 'patch items require prepared transaction');
                    END
                    """
                )
                connection.execute(
                    """
                    CREATE TRIGGER workspace_patch_transaction_items_no_update
                    BEFORE UPDATE ON workspace_patch_transaction_items
                    BEGIN
                        SELECT RAISE(ABORT, 'workspace patch transaction items are immutable');
                    END
                    """
                )
                connection.execute(
                    """
                    CREATE TRIGGER workspace_patch_transaction_items_delete_terminal
                    BEFORE DELETE ON workspace_patch_transaction_items
                    WHEN NOT EXISTS (
                        SELECT 1 FROM workspace_patch_transactions
                        WHERE transaction_id = OLD.transaction_id
                          AND status IN ('committed', 'rolled_back')
                    )
                    BEGIN
                        SELECT RAISE(ABORT, 'active patch recovery data cannot be deleted');
                    END
                    """
                )
                connection.execute(
                    """
                    INSERT INTO runtime_store_schema_migrations (version, applied_at)
                    VALUES (8, ?)
                    """,
                    (datetime.now(UTC).isoformat(),),
                )

    def register_worker(
        self,
        worker_id: str,
        *,
        lease_seconds: float = 30.0,
        now: datetime | None = None,
    ) -> WorkerLease:
        """注册 Worker；仅允许创建新租约或接管已过期的同名 Worker。"""
        worker_id = self._validate_worker_id(worker_id)
        duration = self._validate_lease_seconds(lease_seconds)
        token = uuid4()
        with self._event_store.transaction() as connection:
            timestamp = normalize_utc_timestamp(now or datetime.now(UTC), "now")
            expires_at = timestamp + timedelta(seconds=duration)
            row = connection.execute(
                "SELECT lease_token, lease_expires_at FROM runtime_workers WHERE worker_id = ?",
                (worker_id,),
            ).fetchone()
            if row is not None:
                current_expiry = self._decode_lease_timestamp(row["lease_expires_at"])
                if current_expiry > timestamp:
                    raise WorkerLeaseConflictError(f"worker_id={worker_id} 仍持有有效租约")
                connection.execute(
                    """
                    UPDATE runtime_workers
                    SET lease_token = ?, registered_at = ?, heartbeat_at = ?,
                        lease_expires_at = ?
                    WHERE worker_id = ?
                    """,
                    (
                        str(token),
                        self._encode_lease_timestamp(timestamp),
                        self._encode_lease_timestamp(timestamp),
                        self._encode_lease_timestamp(expires_at),
                        worker_id,
                    ),
                )
            else:
                connection.execute(
                    """
                    INSERT INTO runtime_workers (
                        worker_id, lease_token, registered_at, heartbeat_at, lease_expires_at
                    ) VALUES (?, ?, ?, ?, ?)
                    """,
                    (
                        worker_id,
                        str(token),
                        self._encode_lease_timestamp(timestamp),
                        self._encode_lease_timestamp(timestamp),
                        self._encode_lease_timestamp(expires_at),
                    ),
                )
        return WorkerLease(
            worker_id=worker_id,
            lease_token=token,
            registered_at=timestamp,
            heartbeat_at=timestamp,
            expires_at=expires_at,
        )

    def heartbeat_worker(
        self,
        worker_id: str,
        lease_token: UUID,
        *,
        lease_seconds: float = 30.0,
        now: datetime | None = None,
        run_id: UUID | None = None,
        run_lease_token: UUID | None = None,
    ) -> WorkerLease:
        """续租 Worker 和其运行租约；可选验证当前任务仍由该租约持有。"""
        worker_id = self._validate_worker_id(worker_id)
        if not isinstance(lease_token, UUID):
            raise TypeError("lease_token 必须是 UUID")
        if (run_id is None) != (run_lease_token is None):
            raise ValueError("run_id 和 run_lease_token 必须同时提供")
        if run_id is not None and (
            not isinstance(run_id, UUID) or not isinstance(run_lease_token, UUID)
        ):
            raise TypeError("run_id 和 run_lease_token 必须是 UUID")
        duration = self._validate_lease_seconds(lease_seconds)
        with self._event_store.transaction() as connection:
            timestamp = normalize_utc_timestamp(now or datetime.now(UTC), "now")
            expires_at = timestamp + timedelta(seconds=duration)
            timestamp_text = self._encode_lease_timestamp(timestamp)
            expires_text = self._encode_lease_timestamp(expires_at)
            cursor = connection.execute(
                """
                UPDATE runtime_workers
                SET heartbeat_at = ?, lease_expires_at = ?
                WHERE worker_id = ? AND lease_token = ? AND lease_expires_at > ?
                """,
                (timestamp_text, expires_text, worker_id, str(lease_token), timestamp_text),
            )
            if cursor.rowcount != 1:
                raise WorkerLeaseLostError(f"worker_id={worker_id} 的心跳租约已失效")
            connection.execute(
                """
                UPDATE runtime_run_leases
                SET heartbeat_at = ?, lease_expires_at = ?
                WHERE worker_id = ? AND worker_lease_token = ?
                  AND EXISTS (
                      SELECT 1 FROM runtime_runs
                      WHERE runtime_runs.run_id = runtime_run_leases.run_id
                        AND runtime_runs.status = 'running'
                  )
                """,
                (timestamp_text, expires_text, worker_id, str(lease_token)),
            )
            if run_id is not None:
                run_row = self._get_run_row(connection, run_id)
                if run_row is None or run_row["status"] != RunStatus.RUNNING.value:
                    raise RunLeaseLostError(f"run_id={run_id} 已不处于 running 状态")
                self._check_run_lease_in_transaction(
                    connection,
                    run_id,
                    run_lease_token,
                    at=timestamp,
                )
            row = connection.execute(
                "SELECT registered_at FROM runtime_workers WHERE worker_id = ?",
                (worker_id,),
            ).fetchone()
        return WorkerLease(
            worker_id=worker_id,
            lease_token=lease_token,
            registered_at=self._decode_lease_timestamp(row["registered_at"]),
            heartbeat_at=timestamp,
            expires_at=expires_at,
        )

    def claim_run(
        self,
        run_id: UUID,
        worker_id: str,
        worker_lease_token: UUID,
        *,
        now: datetime | None = None,
    ) -> RunLease:
        """使用有效 Worker 租约认领 queued 任务，并生成 fencing generation。"""
        if not isinstance(run_id, UUID):
            raise TypeError("run_id 必须是 UUID")
        worker_id = self._validate_worker_id(worker_id)
        if not isinstance(worker_lease_token, UUID):
            raise TypeError("worker_lease_token 必须是 UUID")
        with self._event_store.transaction() as connection:
            timestamp = normalize_utc_timestamp(now or datetime.now(UTC), "now")
            timestamp_text = self._encode_lease_timestamp(timestamp)
            worker = connection.execute(
                """
                SELECT lease_token, lease_expires_at
                FROM runtime_workers WHERE worker_id = ?
                """,
                (worker_id,),
            ).fetchone()
            if (
                worker is None
                or worker["lease_token"] != str(worker_lease_token)
                or self._decode_lease_timestamp(worker["lease_expires_at"]) <= timestamp
            ):
                raise WorkerLeaseLostError(f"worker_id={worker_id} 没有有效的心跳租约")

            run_row = self._get_run_row(connection, run_id)
            if run_row is None:
                raise RunNotFoundError(f"run_id={run_id} 不存在")
            state = RunState.model_validate_json(run_row["payload_json"])
            if state.status != RunStatus.QUEUED:
                raise RunConflictError("只有 queued 状态的任务才能被 Worker 认领")

            previous = connection.execute(
                """
                SELECT l.*, w.lease_token AS current_worker_token,
                       w.lease_expires_at AS worker_expires_at
                FROM runtime_run_leases AS l
                LEFT JOIN runtime_workers AS w ON w.worker_id = l.worker_id
                WHERE l.run_id = ?
                """,
                (str(run_id),),
            ).fetchone()
            generation = 1
            if previous is not None:
                generation = int(previous["generation"]) + 1
                previous_worker_expiry = (
                    self._decode_lease_timestamp(previous["worker_expires_at"])
                    if previous["worker_expires_at"] is not None
                    else timestamp
                )
                previous_is_active = (
                    previous["lease_expires_at"] > timestamp_text
                    and previous["current_worker_token"] == previous["worker_lease_token"]
                    and previous_worker_expiry > timestamp
                )
                if previous_is_active:
                    raise RunLeaseConflictError(f"run_id={run_id} 已被有效 Worker 认领")
                connection.execute(
                    """
                    UPDATE runtime_run_leases
                    SET worker_id = ?, worker_lease_token = ?, lease_token = ?,
                        generation = ?, acquired_at = ?, heartbeat_at = ?,
                        lease_expires_at = ?
                    WHERE run_id = ?
                    """,
                    (
                        worker_id,
                        str(worker_lease_token),
                        str(uuid4()),
                        generation,
                        timestamp_text,
                        timestamp_text,
                        worker["lease_expires_at"],
                        str(run_id),
                    ),
                )
                row = connection.execute(
                    "SELECT * FROM runtime_run_leases WHERE run_id = ?",
                    (str(run_id),),
                ).fetchone()
            else:
                token = uuid4()
                connection.execute(
                    """
                    INSERT INTO runtime_run_leases (
                        run_id, worker_id, worker_lease_token, lease_token,
                        generation, acquired_at, heartbeat_at, lease_expires_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        str(run_id),
                        worker_id,
                        str(worker_lease_token),
                        str(token),
                        generation,
                        timestamp_text,
                        timestamp_text,
                        worker["lease_expires_at"],
                    ),
                )
                row = connection.execute(
                    "SELECT * FROM runtime_run_leases WHERE run_id = ?",
                    (str(run_id),),
                ).fetchone()
        return self._run_lease_from_row(row)

    def get_run_lease(self, run_id: UUID) -> RunLease | None:
        """读取运行当前租约，供运行协调和监控使用。"""
        if not isinstance(run_id, UUID):
            raise TypeError("run_id 必须是 UUID")
        with self._event_store.transaction() as connection:
            row = connection.execute(
                "SELECT * FROM runtime_run_leases WHERE run_id = ?",
                (str(run_id),),
            ).fetchone()
        return self._run_lease_from_row(row) if row is not None else None

    def release_run_lease(
        self,
        run_id: UUID,
        lease_token: UUID,
        *,
        now: datetime | None = None,
    ) -> bool:
        """释放已不处于 running 的运行租约；运行中任务必须等待完成或租约过期。"""
        if not isinstance(run_id, UUID) or not isinstance(lease_token, UUID):
            raise TypeError("run_id 和 lease_token 必须是 UUID")
        with self._event_store.transaction() as connection:
            run_row = self._get_run_row(connection, run_id)
            if run_row is None:
                raise RunNotFoundError(f"run_id={run_id} 不存在")
            if run_row["status"] == RunStatus.RUNNING.value:
                raise RunLeaseConflictError("running 任务不能主动释放租约")
            released_at = self._encode_lease_timestamp(
                normalize_utc_timestamp(now or datetime.now(UTC), "now")
            )
            cursor = connection.execute(
                """
                UPDATE runtime_run_leases
                SET heartbeat_at = ?, lease_expires_at = ?
                WHERE run_id = ? AND lease_token = ?
                """,
                (released_at, released_at, str(run_id), str(lease_token)),
            )
            return cursor.rowcount == 1

    def reap_expired_runs(
        self,
        *,
        now: datetime | None = None,
        limit: int = 100,
    ) -> tuple[RunState, ...]:
        """将心跳或运行租约过期的 running 任务原子标记为 interrupted。"""
        self._validate_page_size(limit)
        with self._event_store.transaction() as connection:
            timestamp = normalize_utc_timestamp(now or datetime.now(UTC), "now")
            timestamp_text = self._encode_lease_timestamp(timestamp)
            rows = connection.execute(
                """
                SELECT r.run_id, r.payload_json, l.lease_token
                FROM runtime_runs AS r
                LEFT JOIN runtime_run_leases AS l ON l.run_id = r.run_id
                LEFT JOIN runtime_workers AS w ON w.worker_id = l.worker_id
                WHERE r.status = ?
                  AND (
                      l.run_id IS NULL
                      OR l.lease_expires_at <= ?
                      OR w.worker_id IS NULL
                      OR l.worker_lease_token != w.lease_token
                      OR w.lease_expires_at <= ?
                  )
                ORDER BY COALESCE(l.lease_expires_at, '') ASC, r.run_id ASC
                LIMIT ?
                """,
                (RunStatus.RUNNING.value, timestamp_text, timestamp_text, limit),
            ).fetchall()
            interrupted_runs: list[RunState] = []
            for row in rows:
                state = RunState.model_validate_json(row["payload_json"])
                if state.status != RunStatus.RUNNING:
                    continue
                interrupted = state.transition(RunStatus.INTERRUPTED, at=timestamp)
                event = RuntimeEventDraft(
                    run_id=interrupted.run_id,
                    session_id=interrupted.session_id,
                    type=RuntimeEventType.RUN_INTERRUPTED,
                    created_at=timestamp,
                    state_revision=interrupted.revision,
                    data=RunInterruptedData(
                        reason="Worker 心跳或运行租约过期，任务已被安全回收"
                    ),
                )
                cursor = connection.execute(
                    """
                    UPDATE runtime_runs
                    SET revision = ?, status = ?, payload_json = ?
                    WHERE run_id = ? AND revision = ? AND status = ?
                    """,
                    (
                        interrupted.revision,
                        interrupted.status.value,
                        interrupted.model_dump_json(),
                        str(interrupted.run_id),
                        state.revision,
                        RunStatus.RUNNING.value,
                    ),
                )
                if cursor.rowcount != 1:
                    continue
                self._event_store.append_many_in_transaction(connection, (event,))
                interrupted_runs.append(interrupted)
        return tuple(interrupted_runs)

    @staticmethod
    def _run_lease_from_row(row: sqlite3.Row) -> RunLease:
        return RunLease(
            run_id=UUID(row["run_id"]),
            worker_id=row["worker_id"],
            worker_lease_token=UUID(row["worker_lease_token"]),
            lease_token=UUID(row["lease_token"]),
            generation=int(row["generation"]),
            acquired_at=SQLiteRuntimeStore._decode_lease_timestamp(row["acquired_at"]),
            heartbeat_at=SQLiteRuntimeStore._decode_lease_timestamp(row["heartbeat_at"]),
            expires_at=SQLiteRuntimeStore._decode_lease_timestamp(row["lease_expires_at"]),
        )

    @staticmethod
    def _encode_lease_timestamp(value: datetime) -> str:
        return normalize_utc_timestamp(value, "timestamp").isoformat(timespec="microseconds")

    @staticmethod
    def _decode_lease_timestamp(value: str) -> datetime:
        return datetime.fromisoformat(value).astimezone(UTC)

    @staticmethod
    def _validate_worker_id(value: str) -> str:
        if not isinstance(value, str) or not value or value != value.strip():
            raise ValueError("worker_id 不能为空或包含首尾空白")
        if len(value) > 128:
            raise ValueError("worker_id 长度不能超过 128")
        return value

    @staticmethod
    def _validate_lease_seconds(value: float) -> float:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise TypeError("lease_seconds 必须是数字")
        if not math.isfinite(value) or value <= 0:
            raise ValueError("lease_seconds 必须是有限的正数")
        return float(value)

    @staticmethod
    def _check_run_lease_in_transaction(
        connection: sqlite3.Connection,
        run_id: UUID,
        lease_token: UUID | None,
        *,
        at: datetime | None = None,
        allow_expired: bool = False,
    ) -> None:
        """在业务写事务内校验 fencing token 和双层租约有效期。"""
        timestamp = normalize_utc_timestamp(at or datetime.now(UTC), "lease_at")
        row = connection.execute(
            """
            SELECT l.lease_token, l.worker_lease_token, l.lease_expires_at,
                   w.lease_token AS current_worker_token,
                   w.lease_expires_at AS worker_expires_at
            FROM runtime_run_leases AS l
            LEFT JOIN runtime_workers AS w ON w.worker_id = l.worker_id
            WHERE l.run_id = ?
            """,
            (str(run_id),),
        ).fetchone()
        if row is None:
            if lease_token is not None:
                raise RunLeaseLostError(f"run_id={run_id} 的运行租约不存在")
            return
        worker_token_matches = row["worker_lease_token"] == row["current_worker_token"]
        worker_expiry = (
            SQLiteRuntimeStore._decode_lease_timestamp(row["worker_expires_at"])
            if row["worker_expires_at"] is not None
            else None
        )
        run_expiry = SQLiteRuntimeStore._decode_lease_timestamp(row["lease_expires_at"])
        is_active = (
            worker_token_matches
            and worker_expiry is not None
            and worker_expiry > timestamp
            and run_expiry > timestamp
        )
        if lease_token is None:
            if allow_expired and not is_active:
                return
            raise RunLeaseLostError(f"run_id={run_id} 的运行租约需要有效 fencing token")
        if row["lease_token"] != str(lease_token) or not is_active:
            raise RunLeaseLostError(f"run_id={run_id} 的运行租约已失效或 fencing token 不匹配")

    def create_run(self, state: RunState) -> RunState:
        """创建 revision=0 的排队任务；相同初始快照的重试具有幂等性。"""
        if not isinstance(state, RunState):
            raise TypeError("state 必须是 RunState 实例")
        if state.status != RunStatus.QUEUED or state.revision != 0:
            raise ValueError("新运行必须处于 queued 状态且 revision 为 0")
        if state.message_cursor != 0:
            raise ValueError("新运行的 message_cursor 必须为 0")

        with self._event_store.transaction() as connection:
            row = connection.execute(
                "SELECT payload_json FROM runtime_runs WHERE run_id = ?",
                (str(state.run_id),),
            ).fetchone()
            if row is not None:
                stored = RunState.model_validate_json(row["payload_json"])
                if stored == state:
                    return stored
                raise RunConflictError(f"run_id={state.run_id} 已存在且内容不同")

            self._insert_run(connection, state)
            return state

    def get_run(self, run_id: UUID) -> RunState | None:
        """按运行 ID 读取不可变状态快照；不存在时返回 None。"""
        if not isinstance(run_id, UUID):
            raise TypeError("run_id 必须是 UUID")
        with self._event_store.transaction() as connection:
            row = connection.execute(
                "SELECT payload_json FROM runtime_runs WHERE run_id = ?",
                (str(run_id),),
            ).fetchone()
        if row is None:
            return None
        return RunState.model_validate_json(row["payload_json"])

    def save_run(
        self,
        state: RunState,
        *,
        expected_revision: int,
        lease_token: UUID | None = None,
        lease_at: datetime | None = None,
    ) -> RunState:
        """使用 revision compare-and-swap 保存状态，并在存在租约时执行 fencing。"""
        self._validate_next_revision(state, expected_revision)
        with self._event_store.transaction() as connection:
            row = self._get_run_row(connection, state.run_id)
            if row is None:
                raise RunNotFoundError(f"run_id={state.run_id} 不存在")
            self._check_run_lease_in_transaction(
                connection,
                state.run_id,
                lease_token,
                at=lease_at,
            )
            self._check_run_revision(row, state, expected_revision)
            self._check_message_cursor(connection, state)

            connection.execute(
                """
                UPDATE runtime_runs
                SET revision = ?, status = ?, payload_json = ?
                WHERE run_id = ? AND revision = ?
                """,
                (
                    state.revision,
                    state.status.value,
                    state.model_dump_json(),
                    str(state.run_id),
                    expected_revision,
                ),
            )
        return state

    def append_message(
        self,
        session_id: UUID,
        run_id: UUID,
        message: Message,
        *,
        expected_session_sequence: int | None = None,
        lease_token: UUID | None = None,
        lease_at: datetime | None = None,
    ) -> StoredMessage:
        """追加一条消息并分配会话内序号；相同消息 ID 的相同重试不会重复插入。"""
        stored = self.append_messages(
            session_id,
            run_id,
            (message,),
            expected_session_sequence=expected_session_sequence,
            lease_token=lease_token,
            lease_at=lease_at,
        )
        return stored[0]

    def append_messages(
        self,
        session_id: UUID,
        run_id: UUID,
        messages: Iterable[Message],
        *,
        expected_session_sequence: int | None = None,
        lease_token: UUID | None = None,
        lease_at: datetime | None = None,
    ) -> tuple[StoredMessage, ...]:
        """在一个事务中追加消息批次，并按输入顺序分配连续会话序号。"""
        if not isinstance(session_id, UUID) or not isinstance(run_id, UUID):
            raise TypeError("session_id 和 run_id 必须是 UUID")
        items = tuple(messages)
        if any(not isinstance(message, Message) for message in items):
            raise TypeError("messages 中的每一项都必须是 Message")
        self._validate_unique_message_ids(items)
        self._validate_optional_sequence(expected_session_sequence)

        if not items:
            return ()

        with self._event_store.transaction() as connection:
            self._check_run_lease_in_transaction(
                connection,
                run_id,
                lease_token,
                at=lease_at,
            )
            return self._append_messages_in_transaction(
                connection,
                session_id,
                run_id,
                items,
                expected_session_sequence=expected_session_sequence,
            )


    def get_tool_invocation(
        self,
        run_id: UUID,
        tool_call_id: UUID,
    ) -> StoredToolInvocation | None:
        """读取单次工具调用的持久化执行阶段和结果。"""
        if not isinstance(run_id, UUID) or not isinstance(tool_call_id, UUID):
            raise TypeError("run_id 和 tool_call_id 必须是 UUID")
        with self._event_store.transaction() as connection:
            row = connection.execute(
                """
                SELECT * FROM tool_invocations
                WHERE run_id = ? AND tool_call_id = ?
                """,
                (str(run_id), str(tool_call_id)),
            ).fetchone()
        return self._stored_tool_invocation(row) if row is not None else None

    def list_tool_invocations(self, run_id: UUID) -> tuple[StoredToolInvocation, ...]:
        """按 assistant 消息顺序和消息内调用顺序列出工具调用记录。"""
        if not isinstance(run_id, UUID):
            raise TypeError("run_id 必须是 UUID")
        with self._event_store.transaction() as connection:
            if self._get_run_row(connection, run_id) is None:
                raise RunNotFoundError(f"run_id={run_id} 不存在")
            rows = connection.execute(
                """
                SELECT tool_invocations.*
                FROM tool_invocations
                JOIN session_messages
                    ON session_messages.message_id = tool_invocations.assistant_message_id
                WHERE tool_invocations.run_id = ?
                ORDER BY session_messages.sequence ASC, tool_invocations.call_index ASC
                """,
                (str(run_id),),
            ).fetchall()
        return tuple(self._stored_tool_invocation(row) for row in rows)


    def get_tool_approval(self, approval_id: UUID) -> StoredToolApproval | None:
        """按审批请求 ID 读取审批状态和不可变绑定。"""
        if not isinstance(approval_id, UUID):
            raise TypeError("approval_id 必须是 UUID")
        with self._event_store.transaction() as connection:
            row = connection.execute(
                "SELECT * FROM tool_approvals WHERE approval_id = ?",
                (str(approval_id),),
            ).fetchone()
        return self._stored_tool_approval(row) if row is not None else None

    def get_tool_approval_for_call(
        self,
        run_id: UUID,
        tool_call_id: UUID,
    ) -> StoredToolApproval | None:
        """按运行和工具调用读取唯一审批请求。"""
        if not isinstance(run_id, UUID) or not isinstance(tool_call_id, UUID):
            raise TypeError("run_id 和 tool_call_id 必须是 UUID")
        with self._event_store.transaction() as connection:
            row = connection.execute(
                """
                SELECT * FROM tool_approvals
                WHERE run_id = ? AND tool_call_id = ?
                """,
                (str(run_id), str(tool_call_id)),
            ).fetchone()
        return self._stored_tool_approval(row) if row is not None else None

    def list_tool_approvals(self, run_id: UUID) -> tuple[StoredToolApproval, ...]:
        """按创建时间列出某次运行的审批请求和最终决策。"""
        if not isinstance(run_id, UUID):
            raise TypeError("run_id 必须是 UUID")
        with self._event_store.transaction() as connection:
            if self._get_run_row(connection, run_id) is None:
                raise RunNotFoundError(f"run_id={run_id} 不存在")
            rows = connection.execute(
                """
                SELECT * FROM tool_approvals
                WHERE run_id = ?
                ORDER BY created_at ASC, approval_id ASC
                """,
                (str(run_id),),
            ).fetchall()
        return tuple(self._stored_tool_approval(row) for row in rows)

    @staticmethod
    def _validate_workspace_owner_id(owner_id: str) -> str:
        """校验来自可信主体解析器的登记所有者标识。"""
        if not isinstance(owner_id, str) or len(owner_id) > 128:
            raise TypeError("owner_id 必须是 1 到 128 个字符的文本")
        validate_trimmed_name(owner_id, "owner_id")
        if any(ord(character) < 32 or ord(character) == 127 for character in owner_id):
            raise ValueError("owner_id 不能包含控制字符")
        return owner_id

    def register_workspace_registration(
        self,
        record: WorkspaceRegistrationRecord,
    ) -> WorkspaceRegistrationRecord:
        """追加工作区登记；唯一约束按 owner_id 隔离名称和根路径。"""
        if not isinstance(record, WorkspaceRegistrationRecord):
            raise TypeError("record 必须是 WorkspaceRegistrationRecord 实例")
        # 即使调用方通过 model_construct 创建实例，也必须在仓储边界重新校验。
        record = WorkspaceRegistrationRecord.model_validate(record.model_dump())
        self._validate_workspace_owner_id(record.owner_id)
        if record.unregistered_at is not None:
            raise ValueError("新工作区登记不能带有 unregistered_at")

        with self._event_store.transaction() as connection:
            try:
                connection.execute(
                    """
                    INSERT INTO workspace_registrations (
                        workspace_id, owner_id, name, name_key, root_path,
                        root_device, root_inode, registered_at, unregistered_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL)
                    """,
                    (
                        str(record.workspace_id),
                        record.owner_id,
                        record.name,
                        record.name.casefold(),
                        record.root_path,
                        record.root_device,
                        record.root_inode,
                        record.registered_at.isoformat(timespec="microseconds"),
                    ),
                )
            except sqlite3.IntegrityError as error:
                raise WorkspaceRegistrationConflictError(
                    "工作区 ID、名称或根路径已由该主体登记"
                ) from error
        return record

    def list_workspace_registrations(
        self,
        owner_id: str,
        *,
        include_unregistered: bool = False,
    ) -> tuple[WorkspaceRegistrationRecord, ...]:
        """只读取指定安全主体的工作区登记；默认隐藏已注销记录。"""
        owner_id = self._validate_workspace_owner_id(owner_id)
        if not isinstance(include_unregistered, bool):
            raise TypeError("include_unregistered 必须是布尔值")

        query = "SELECT * FROM workspace_registrations WHERE owner_id = ?"
        if not include_unregistered:
            query += " AND unregistered_at IS NULL"
        query += " ORDER BY registered_at ASC, workspace_id ASC"
        with self._event_store.transaction() as connection:
            rows = connection.execute(query, (owner_id,)).fetchall()
        return tuple(self._stored_workspace_registration(row) for row in rows)

    def get_workspace_registration(
        self,
        owner_id: str,
        workspace_id: UUID,
    ) -> WorkspaceRegistrationRecord | None:
        """按安全主体读取仍有效的工作区登记，避免跨主体枚举。"""
        owner_id = self._validate_workspace_owner_id(owner_id)
        if not isinstance(workspace_id, UUID):
            raise TypeError("workspace_id 必须是 UUID")
        with self._event_store.transaction() as connection:
            row = connection.execute(
                """
                SELECT * FROM workspace_registrations
                WHERE owner_id = ? AND workspace_id = ? AND unregistered_at IS NULL
                """,
                (owner_id, str(workspace_id)),
            ).fetchone()
        return self._stored_workspace_registration(row) if row is not None else None

    def unregister_workspace_registration(
        self,
        owner_id: str,
        workspace_id: UUID,
        *,
        at: datetime | None = None,
    ) -> bool:
        """按 owner_id 原子注销工作区；保留原始登记证据且只能注销一次。"""
        owner_id = self._validate_workspace_owner_id(owner_id)
        if not isinstance(workspace_id, UUID):
            raise TypeError("workspace_id 必须是 UUID")
        timestamp = normalize_utc_timestamp(at or datetime.now(UTC), "at")
        with self._event_store.transaction() as connection:
            row = connection.execute(
                """
                SELECT registered_at FROM workspace_registrations
                WHERE owner_id = ? AND workspace_id = ? AND unregistered_at IS NULL
                """,
                (owner_id, str(workspace_id)),
            ).fetchone()
            if row is None:
                return False
            pending = connection.execute(
                """
                SELECT 1 FROM workspace_patch_transactions
                WHERE owner_id = ? AND workspace_id = ?
                  AND status IN ('prepared', 'recovery_required')
                LIMIT 1
                """,
                (owner_id, str(workspace_id)),
            ).fetchone()
            if pending is not None:
                raise WorkspaceRegistrationConflictError(
                    "工作区存在未完成的多文件补丁事务，必须先恢复"
                )
            registered_at = datetime.fromisoformat(row["registered_at"])
            if timestamp < registered_at:
                raise ValueError("工作区注销时间不能早于登记时间")

            cursor = connection.execute(
                """
                UPDATE workspace_registrations
                SET unregistered_at = ?
                WHERE owner_id = ? AND workspace_id = ? AND unregistered_at IS NULL
                """,
                (
                    timestamp.isoformat(timespec="microseconds"),
                    owner_id,
                    str(workspace_id),
                ),
            )
            return cursor.rowcount == 1

    @contextmanager
    def workspace_patch_write_lock(self) -> Iterator[None]:
        """串行化 Forge 对工作区文件的写入和多文件补丁事务。"""
        with self._event_store.transaction():
            yield

    def create_workspace_patch_transaction(
        self,
        record: WorkspacePatchTransactionRecord,
        items: Iterable[WorkspacePatchTransactionItem],
    ) -> WorkspacePatchTransactionRecord:
        """先持久化完整恢复清单，再允许任何工作区文件被替换。"""
        if not isinstance(record, WorkspacePatchTransactionRecord):
            raise TypeError("record 必须是 WorkspacePatchTransactionRecord 实例")
        record = WorkspacePatchTransactionRecord.model_validate(record.model_dump())
        if record.status != WorkspacePatchTransactionStatus.PREPARED:
            raise ValueError("新补丁事务必须处于 prepared 状态")
        if record.completed_at is not None:
            raise ValueError("新补丁事务不能包含 completed_at")
        self._validate_workspace_owner_id(record.owner_id)

        normalized_items = tuple(
            WorkspacePatchTransactionItem.model_validate(item.model_dump())
            for item in items
        )
        if len(normalized_items) != record.item_count:
            raise ValueError("事务 item_count 与文件清单数量不一致")
        if tuple(item.ordinal for item in normalized_items) != tuple(
            range(len(normalized_items))
        ):
            raise ValueError("事务文件 ordinal 必须从 0 连续递增")
        if any(item.transaction_id != record.transaction_id for item in normalized_items):
            raise ValueError("事务文件必须引用相同 transaction_id")
        if len({item.path for item in normalized_items}) != len(normalized_items):
            raise ValueError("同一事务不能重复修改相对路径")
        total_bytes = sum(
            len(item.original_content) + len(item.new_content)
            for item in normalized_items
        )
        if total_bytes != record.total_bytes:
            raise ValueError("事务 total_bytes 与恢复内容大小不一致")
        manifest = _workspace_patch_manifest_sha256(
            record.transaction_id,
            record.workspace_id,
            normalized_items,
        )
        if manifest != record.manifest_sha256:
            raise ValueError("事务 manifest_sha256 与文件清单不一致")

        with self._event_store.transaction() as connection:
            workspace = connection.execute(
                """
                SELECT 1 FROM workspace_registrations
                WHERE owner_id = ? AND workspace_id = ? AND unregistered_at IS NULL
                """,
                (record.owner_id, str(record.workspace_id)),
            ).fetchone()
            if workspace is None:
                raise WorkspacePatchTransactionConflictError(
                    "补丁事务必须绑定当前主体仍有效的工作区"
                )
            try:
                connection.execute(
                    """
                    INSERT INTO workspace_patch_transactions (
                        transaction_id, owner_id, workspace_id, status, item_count,
                        total_bytes, manifest_sha256, created_at, completed_at, error_code
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL)
                    """,
                    (
                        str(record.transaction_id),
                        record.owner_id,
                        str(record.workspace_id),
                        record.status.value,
                        record.item_count,
                        record.total_bytes,
                        record.manifest_sha256,
                        record.created_at.isoformat(timespec="microseconds"),
                    ),
                )
                connection.executemany(
                    """
                    INSERT INTO workspace_patch_transaction_items (
                        transaction_id, ordinal, path, original_sha256, new_sha256,
                        original_content, new_content, additions, deletions, hunks
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    [
                        (
                            str(item.transaction_id),
                            item.ordinal,
                            item.path,
                            item.original_sha256,
                            item.new_sha256,
                            sqlite3.Binary(item.original_content),
                            sqlite3.Binary(item.new_content),
                            item.additions,
                            item.deletions,
                            item.hunks,
                        )
                        for item in normalized_items
                    ],
                )
            except sqlite3.IntegrityError as error:
                raise WorkspacePatchTransactionConflictError(
                    "工作区已有活动补丁事务，或事务清单违反持久化约束"
                ) from error
        return record

    @staticmethod
    def _stored_workspace_patch_transaction(
        row: sqlite3.Row,
    ) -> WorkspacePatchTransactionRecord:
        """将事务日志元数据转换为经过生命周期校验的模型。"""
        return WorkspacePatchTransactionRecord(
            transaction_id=UUID(row["transaction_id"]),
            owner_id=row["owner_id"],
            workspace_id=UUID(row["workspace_id"]),
            status=WorkspacePatchTransactionStatus(row["status"]),
            item_count=int(row["item_count"]),
            total_bytes=int(row["total_bytes"]),
            manifest_sha256=row["manifest_sha256"],
            created_at=datetime.fromisoformat(row["created_at"]),
            completed_at=(
                datetime.fromisoformat(row["completed_at"])
                if row["completed_at"] is not None
                else None
            ),
            error_code=row["error_code"],
        )

    @staticmethod
    def _stored_workspace_patch_transaction_item(
        row: sqlite3.Row,
    ) -> WorkspacePatchTransactionItem:
        """将事务文件 BLOB 转换为摘要与内容绑定的不可变模型。"""
        return WorkspacePatchTransactionItem(
            transaction_id=UUID(row["transaction_id"]),
            ordinal=int(row["ordinal"]),
            path=row["path"],
            original_sha256=row["original_sha256"],
            new_sha256=row["new_sha256"],
            original_content=bytes(row["original_content"]),
            new_content=bytes(row["new_content"]),
            additions=int(row["additions"]),
            deletions=int(row["deletions"]),
            hunks=int(row["hunks"]),
        )

    def _get_workspace_patch_transaction_in_transaction(
        self,
        connection: sqlite3.Connection,
        transaction_id: UUID,
    ) -> tuple[
        WorkspacePatchTransactionRecord,
        tuple[WorkspacePatchTransactionItem, ...],
    ] | None:
        """在调用方持有的 SQLite 写事务中读取事务元数据和恢复 BLOB。"""
        row = connection.execute(
            """
            SELECT * FROM workspace_patch_transactions
            WHERE transaction_id = ?
            """,
            (str(transaction_id),),
        ).fetchone()
        if row is None:
            return None
        record = self._stored_workspace_patch_transaction(row)
        item_rows = connection.execute(
            """
            SELECT * FROM workspace_patch_transaction_items
            WHERE transaction_id = ?
            ORDER BY ordinal ASC
            """,
            (str(transaction_id),),
        ).fetchall()
        items = tuple(
            self._stored_workspace_patch_transaction_item(item_row)
            for item_row in item_rows
        )
        if record.status in {
            WorkspacePatchTransactionStatus.PREPARED,
            WorkspacePatchTransactionStatus.RECOVERY_REQUIRED,
        }:
            if len(items) != record.item_count:
                raise WorkspacePatchTransactionConflictError(
                    "活动补丁事务的恢复文件数量不完整"
                )
            if sum(
                len(item.original_content) + len(item.new_content)
                for item in items
            ) != record.total_bytes:
                raise WorkspacePatchTransactionConflictError(
                    "活动补丁事务的恢复内容大小不一致"
                )
            if _workspace_patch_manifest_sha256(
                record.transaction_id,
                record.workspace_id,
                items,
            ) != record.manifest_sha256:
                raise WorkspacePatchTransactionConflictError(
                    "活动补丁事务的清单摘要不匹配"
                )
        elif items:
            raise WorkspacePatchTransactionConflictError(
                "已完成补丁事务不应继续保留文件正文"
            )
        return record, items

    @contextmanager
    def workspace_patch_transaction_lock(
        self,
        transaction_id: UUID,
    ) -> Iterator[
        tuple[
            sqlite3.Connection,
            tuple[
                WorkspacePatchTransactionRecord,
                tuple[WorkspacePatchTransactionItem, ...],
            ] | None,
        ]
    ]:
        """持有 SQLite 写锁期间检查并处理文件；崩溃会留下可恢复的 prepared 日志。"""
        if not isinstance(transaction_id, UUID):
            raise TypeError("transaction_id 必须是 UUID")
        with self._event_store.transaction() as connection:
            stored = self._get_workspace_patch_transaction_in_transaction(
                connection,
                transaction_id,
            )
            yield connection, stored

    def get_pending_workspace_patch_transaction(
        self,
        owner_id: str,
        workspace_id: UUID,
    ) -> tuple[
        WorkspacePatchTransactionRecord,
        tuple[WorkspacePatchTransactionItem, ...],
    ] | None:
        """读取指定主体/工作区唯一的活动补丁事务。"""
        owner_id = self._validate_workspace_owner_id(owner_id)
        if not isinstance(workspace_id, UUID):
            raise TypeError("workspace_id 必须是 UUID")
        with self._event_store.transaction() as connection:
            row = connection.execute(
                """
                SELECT transaction_id FROM workspace_patch_transactions
                WHERE owner_id = ? AND workspace_id = ?
                  AND status IN ('prepared', 'recovery_required')
                """,
                (owner_id, str(workspace_id)),
            ).fetchone()
            if row is None:
                return None
            stored = self._get_workspace_patch_transaction_in_transaction(
                connection,
                UUID(row["transaction_id"]),
            )
            if stored is None:
                raise WorkspacePatchTransactionConflictError("补丁事务日志意外消失")
            return stored

    def get_workspace_patch_transaction(
        self,
        transaction_id: UUID,
    ) -> tuple[
        WorkspacePatchTransactionRecord,
        tuple[WorkspacePatchTransactionItem, ...],
    ] | None:
        """读取事务状态；终态只保留清单摘要，不保留原始文件正文。"""
        if not isinstance(transaction_id, UUID):
            raise TypeError("transaction_id 必须是 UUID")
        with self._event_store.transaction() as connection:
            return self._get_workspace_patch_transaction_in_transaction(
                connection,
                transaction_id,
            )

    @staticmethod
    def finish_workspace_patch_transaction_in_transaction(
        connection: sqlite3.Connection,
        transaction_id: UUID,
        *,
        status: WorkspacePatchTransactionStatus,
        completed_at: datetime,
    ) -> WorkspacePatchTransactionRecord:
        """在文件操作使用的同一 SQLite 事务中完成或回滚事务日志。"""
        if not connection.in_transaction:
            raise RuntimeStoreError("完成补丁事务需要活动中的 SQLite 事务")
        if status not in {
            WorkspacePatchTransactionStatus.COMMITTED,
            WorkspacePatchTransactionStatus.ROLLED_BACK,
        }:
            raise ValueError("补丁事务只能完成为 committed 或 rolled_back")
        timestamp = normalize_utc_timestamp(completed_at, "completed_at")
        cursor = connection.execute(
            """
            UPDATE workspace_patch_transactions
            SET status = ?, completed_at = ?, error_code = NULL
            WHERE transaction_id = ?
              AND status IN ('prepared', 'recovery_required')
            """,
            (
                status.value,
                timestamp.isoformat(timespec="microseconds"),
                str(transaction_id),
            ),
        )
        if cursor.rowcount != 1:
            raise WorkspacePatchTransactionConflictError(
                "补丁事务已完成、已消失或不再处于活动状态"
            )
        connection.execute(
            """
            DELETE FROM workspace_patch_transaction_items
            WHERE transaction_id = ?
            """,
            (str(transaction_id),),
        )
        row = connection.execute(
            """
            SELECT * FROM workspace_patch_transactions
            WHERE transaction_id = ?
            """,
            (str(transaction_id),),
        ).fetchone()
        return SQLiteRuntimeStore._stored_workspace_patch_transaction(row)

    @staticmethod
    def mark_workspace_patch_transaction_recovery_required_in_transaction(
        connection: sqlite3.Connection,
        transaction_id: UUID,
        *,
        error_code: str,
    ) -> WorkspacePatchTransactionRecord:
        """保留恢复 BLOB 并阻止新的事务覆盖未解决的工作区状态。"""
        if not connection.in_transaction:
            raise RuntimeStoreError("标记补丁恢复状态需要活动中的 SQLite 事务")
        if not isinstance(error_code, str) or not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", error_code):
            raise ValueError("error_code 必须是稳定的小写机器代码")
        cursor = connection.execute(
            """
            UPDATE workspace_patch_transactions
            SET status = 'recovery_required', error_code = ?
            WHERE transaction_id = ?
              AND status IN ('prepared', 'recovery_required')
            """,
            (error_code, str(transaction_id)),
        )
        if cursor.rowcount != 1:
            raise WorkspacePatchTransactionConflictError(
                "补丁事务已完成、已消失或不再处于活动状态"
            )
        row = connection.execute(
            """
            SELECT * FROM workspace_patch_transactions
            WHERE transaction_id = ?
            """,
            (str(transaction_id),),
        ).fetchone()
        return SQLiteRuntimeStore._stored_workspace_patch_transaction(row)

    def record_workspace_change_review(
        self,
        record: WorkspaceChangeReviewRecord,
    ) -> WorkspaceChangeReviewRecord:
        """将审查快照追加到账本；同一工具调用重放只返回原记录。"""
        if not isinstance(record, WorkspaceChangeReviewRecord):
            raise TypeError("record 必须是 WorkspaceChangeReviewRecord 实例")

        with self._event_store.transaction() as connection:
            invocation = connection.execute(
                """
                SELECT name, status FROM tool_invocations
                WHERE run_id = ? AND tool_call_id = ?
                """,
                (str(record.run_id), str(record.tool_call_id)),
            ).fetchone()
            if (
                invocation is None
                or invocation["name"] != "workspace.review_changes"
                or invocation["status"] != ToolInvocationStatus.EXECUTING.value
            ):
                raise WorkspaceChangeReviewConflictError(
                    "审查记录必须关联正在执行的 workspace.review_changes 工具调用"
                )

            existing = connection.execute(
                """
                SELECT * FROM workspace_change_reviews
                WHERE run_id = ? AND tool_call_id = ?
                """,
                (str(record.run_id), str(record.tool_call_id)),
            ).fetchone()
            if existing is not None:
                stored = self._stored_workspace_change_review(existing)
                if (
                    stored.review_id == record.review_id
                    and stored.workspace_id == record.workspace_id
                    and stored.snapshot_sha256 == record.snapshot_sha256
                    and stored.verification_ready == record.verification_ready
                ):
                    return stored
                raise WorkspaceChangeReviewConflictError(
                    "同一工具调用已经记录了不同的审查证据，拒绝覆盖原记录"
                )

            try:
                connection.execute(
                    """
                    INSERT INTO workspace_change_reviews (
                        review_id, run_id, tool_call_id, workspace_id,
                        snapshot_sha256, verification_ready, review_json, recorded_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        str(record.review_id),
                        str(record.run_id),
                        str(record.tool_call_id),
                        str(record.workspace_id),
                        record.snapshot_sha256,
                        int(record.verification_ready),
                        record.review_json,
                        record.recorded_at.isoformat(timespec="microseconds"),
                    ),
                )
            except sqlite3.IntegrityError as error:
                raise WorkspaceChangeReviewConflictError(
                    "审查记录 ID 或工具调用关联已被其他记录占用"
                ) from error
        return record

    def get_workspace_change_review_for_tool_call(
        self,
        run_id: UUID,
        tool_call_id: UUID,
    ) -> WorkspaceChangeReviewRecord | None:
        """读取正在执行调用的既有审查证据，用于崩溃后的幂等重放。"""
        if not isinstance(run_id, UUID) or not isinstance(tool_call_id, UUID):
            raise TypeError("run_id 和 tool_call_id 必须是 UUID")
        with self._event_store.transaction() as connection:
            invocation = connection.execute(
                """
                SELECT name, status FROM tool_invocations
                WHERE run_id = ? AND tool_call_id = ?
                """,
                (str(run_id), str(tool_call_id)),
            ).fetchone()
            if (
                invocation is None
                or invocation["name"] != "workspace.review_changes"
                or invocation["status"] != ToolInvocationStatus.EXECUTING.value
            ):
                raise WorkspaceChangeReviewConflictError(
                    "只有正在执行的 workspace.review_changes 调用才能读取重放记录"
                )
            row = connection.execute(
                """
                SELECT * FROM workspace_change_reviews
                WHERE run_id = ? AND tool_call_id = ?
                """,
                (str(run_id), str(tool_call_id)),
            ).fetchone()
        return self._stored_workspace_change_review(row) if row is not None else None

    def get_workspace_change_review(
        self,
        review_id: UUID,
    ) -> WorkspaceChangeReviewRecord | None:
        """按审查 ID 读取完整的不可变快照。"""
        if not isinstance(review_id, UUID):
            raise TypeError("review_id 必须是 UUID")
        with self._event_store.transaction() as connection:
            row = connection.execute(
                "SELECT * FROM workspace_change_reviews WHERE review_id = ?",
                (str(review_id),),
            ).fetchone()
        return self._stored_workspace_change_review(row) if row is not None else None

    def list_workspace_change_reviews(
        self,
        *,
        workspace_id: UUID | None = None,
        run_id: UUID | None = None,
        limit: int = 100,
    ) -> tuple[WorkspaceChangeReviewRecord, ...]:
        """按工作区或运行列出审查记录，最新记录优先；至少需要一个过滤条件。"""
        if workspace_id is not None and not isinstance(workspace_id, UUID):
            raise TypeError("workspace_id 必须是 UUID")
        if run_id is not None and not isinstance(run_id, UUID):
            raise TypeError("run_id 必须是 UUID")
        if workspace_id is None and run_id is None:
            raise ValueError("必须提供 workspace_id 或 run_id")
        self._validate_page_size(limit)

        clauses: list[str] = []
        parameters: list[str | int] = []
        if workspace_id is not None:
            clauses.append("workspace_id = ?")
            parameters.append(str(workspace_id))
        if run_id is not None:
            clauses.append("run_id = ?")
            parameters.append(str(run_id))
        parameters.append(limit)
        with self._event_store.transaction() as connection:
            rows = connection.execute(
                f"""
                SELECT * FROM workspace_change_reviews
                WHERE {" AND ".join(clauses)}
                ORDER BY recorded_at DESC, review_id DESC
                LIMIT ?
                """,
                tuple(parameters),
            ).fetchall()
        return tuple(self._stored_workspace_change_review(row) for row in rows)

    def record_workspace_change_review_verification(
        self,
        record: WorkspaceChangeReviewVerificationRecord,
    ) -> WorkspaceChangeReviewVerificationRecord:
        """追加快照验证结果；同一工具调用重放只返回原结果。"""
        if not isinstance(record, WorkspaceChangeReviewVerificationRecord):
            raise TypeError("record 必须是 WorkspaceChangeReviewVerificationRecord 实例")

        with self._event_store.transaction() as connection:
            invocation = connection.execute(
                """
                SELECT name, status FROM tool_invocations
                WHERE run_id = ? AND tool_call_id = ?
                """,
                (str(record.run_id), str(record.tool_call_id)),
            ).fetchone()
            if (
                invocation is None
                or invocation["name"] != "workspace.verify_changes"
                or invocation["status"] != ToolInvocationStatus.EXECUTING.value
            ):
                raise WorkspaceChangeReviewConflictError(
                    "验证记录必须关联正在执行的 workspace.verify_changes 工具调用"
                )

            review_row = connection.execute(
                """
                SELECT workspace_id, snapshot_sha256
                FROM workspace_change_reviews
                WHERE review_id = ?
                """,
                (str(record.review_id),),
            ).fetchone()
            if (
                review_row is None
                or review_row["workspace_id"] != str(record.workspace_id)
                or review_row["snapshot_sha256"] != record.expected_snapshot_sha256
            ):
                raise WorkspaceChangeReviewConflictError(
                    "验证记录必须引用相同工作区和摘要的持久化原始审查"
                )

            existing = connection.execute(
                """
                SELECT * FROM workspace_change_review_verifications
                WHERE run_id = ? AND tool_call_id = ?
                """,
                (str(record.run_id), str(record.tool_call_id)),
            ).fetchone()
            if existing is not None:
                stored = self._stored_workspace_change_review_verification(existing)
                if (
                    stored.verification_id == record.verification_id
                    and stored.review_id == record.review_id
                    and stored.workspace_id == record.workspace_id
                    and stored.expected_snapshot_sha256 == record.expected_snapshot_sha256
                    and stored.actual_snapshot_sha256 == record.actual_snapshot_sha256
                    and stored.verifiable == record.verifiable
                    and stored.matches == record.matches
                    and stored.reason == record.reason
                ):
                    return stored
                raise WorkspaceChangeReviewConflictError(
                    "同一工具调用已经记录了不同的验证结果，拒绝覆盖原记录"
                )

            try:
                connection.execute(
                    """
                    INSERT INTO workspace_change_review_verifications (
                        verification_id, review_id, run_id, tool_call_id, workspace_id,
                        expected_snapshot_sha256, actual_snapshot_sha256, verifiable,
                        matches, reason, verification_json, recorded_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        str(record.verification_id),
                        str(record.review_id),
                        str(record.run_id),
                        str(record.tool_call_id),
                        str(record.workspace_id),
                        record.expected_snapshot_sha256,
                        record.actual_snapshot_sha256,
                        int(record.verifiable),
                        None if record.matches is None else int(record.matches),
                        record.reason,
                        record.verification_json,
                        record.recorded_at.isoformat(timespec="microseconds"),
                    ),
                )
            except sqlite3.IntegrityError as error:
                raise WorkspaceChangeReviewConflictError(
                    "验证记录 ID 或工具调用关联已被其他记录占用"
                ) from error
        return record

    def get_workspace_change_review_verification_for_tool_call(
        self,
        run_id: UUID,
        tool_call_id: UUID,
    ) -> WorkspaceChangeReviewVerificationRecord | None:
        """读取正在执行调用的既有验证结果，用于崩溃后的幂等重放。"""
        if not isinstance(run_id, UUID) or not isinstance(tool_call_id, UUID):
            raise TypeError("run_id 和 tool_call_id 必须是 UUID")
        with self._event_store.transaction() as connection:
            invocation = connection.execute(
                """
                SELECT name, status FROM tool_invocations
                WHERE run_id = ? AND tool_call_id = ?
                """,
                (str(run_id), str(tool_call_id)),
            ).fetchone()
            if (
                invocation is None
                or invocation["name"] != "workspace.verify_changes"
                or invocation["status"] != ToolInvocationStatus.EXECUTING.value
            ):
                raise WorkspaceChangeReviewConflictError(
                    "只有正在执行的 workspace.verify_changes 调用才能读取重放记录"
                )
            row = connection.execute(
                """
                SELECT * FROM workspace_change_review_verifications
                WHERE run_id = ? AND tool_call_id = ?
                """,
                (str(run_id), str(tool_call_id)),
            ).fetchone()
        return (
            self._stored_workspace_change_review_verification(row)
            if row is not None
            else None
        )

    def list_workspace_change_review_verifications(
        self,
        review_id: UUID,
        *,
        limit: int = 100,
    ) -> tuple[WorkspaceChangeReviewVerificationRecord, ...]:
        """按原始审查 ID 列出不可变的验证历史。"""
        if not isinstance(review_id, UUID):
            raise TypeError("review_id 必须是 UUID")
        self._validate_page_size(limit)
        with self._event_store.transaction() as connection:
            rows = connection.execute(
                """
                SELECT * FROM workspace_change_review_verifications
                WHERE review_id = ?
                ORDER BY recorded_at DESC, verification_id DESC
                LIMIT ?
                """,
                (str(review_id), limit),
            ).fetchall()
        return tuple(
            self._stored_workspace_change_review_verification(row)
            for row in rows
        )

    def _reconcile_tool_invocation(
        self,
        run_id: UUID,
        tool_call_id: UUID,
        *,
        expected_revision: int,
        outcome: ToolCallReconciliationOutcome,
        reviewer_id: str,
        evidence_summary: str,
        result: ToolResult | None = None,
        at: datetime | None = None,
    ) -> RunState:
        """在同一事务中记录人工决策、工具结果、运行快照和审计事件。

        只允许对已中断且租约失效的非 replay_safe executing 调用进行对账。
        确认未执行时保留一次人工审计并允许后续首次执行；确认成功/失败时，
        将 tool 结果消息与调用终态一起提交。
        """
        if not isinstance(run_id, UUID) or not isinstance(tool_call_id, UUID):
            raise TypeError("run_id 和 tool_call_id 必须是 UUID")
        self._validate_non_negative_integer(expected_revision, "expected_revision")
        if not isinstance(outcome, ToolCallReconciliationOutcome):
            try:
                outcome = ToolCallReconciliationOutcome(outcome)
            except (TypeError, ValueError) as error:
                raise ValueError("outcome 不是支持的人工对账结果") from error
        if result is not None and not isinstance(result, ToolResult):
            raise TypeError("result 必须是 ToolResult 或 None")
        requires_result = outcome != ToolCallReconciliationOutcome.CONFIRMED_NOT_EXECUTED
        if requires_result != (result is not None):
            raise ValueError("确认成功或失败时必须提供 ToolResult；确认未执行时不能提供结果")

        timestamp = normalize_utc_timestamp(at or datetime.now(UTC), "at")
        with self._event_store.transaction() as connection:
            run_row = self._get_run_row(connection, run_id)
            if run_row is None:
                raise RunNotFoundError(f"run_id={run_id} 不存在")
            state = RunState.model_validate_json(run_row["payload_json"])
            if state.status != RunStatus.INTERRUPTED:
                raise RunConflictError("只有 interrupted 状态的任务才能人工核对工具结果")

            # 人工操作不能与仍持有有效租约的 Worker 并行，避免覆盖正在执行的真实结果。
            self._check_run_lease_in_transaction(
                connection,
                run_id,
                None,
                at=timestamp,
                allow_expired=True,
            )
            invocation_row = connection.execute(
                """
                SELECT * FROM tool_invocations
                WHERE run_id = ? AND tool_call_id = ?
                """,
                (str(run_id), str(tool_call_id)),
            ).fetchone()
            if invocation_row is None:
                raise ToolInvocationConflictError(
                    f"run_id={run_id} 的工具调用 {tool_call_id} 不存在"
                )
            invocation = self._stored_tool_invocation(invocation_row)
            if (
                invocation.status != ToolInvocationStatus.EXECUTING
                or invocation.replay_safe
            ):
                raise ToolInvocationConflictError(
                    "只有结果未知且未声明 replay_safe 的 executing 调用才能人工核对"
                )
            if invocation.started_at is None or timestamp < invocation.started_at:
                raise ValueError("人工核对时间不能早于工具执行开始时间")

            tool_message: Message | None = None
            result_draft: ToolInvocationResultDraft | None = None
            stored_message: StoredMessage | None = None
            if result is not None:
                if result.tool_call_id != tool_call_id or result.name != invocation.name:
                    raise ToolInvocationConflictError("人工提供的 ToolResult 与原始调用不匹配")
                if (
                    outcome == ToolCallReconciliationOutcome.CONFIRMED_SUCCEEDED
                    and result.error is not None
                ):
                    raise ValueError("confirmed_succeeded 必须提供成功 ToolResult")
                if (
                    outcome == ToolCallReconciliationOutcome.CONFIRMED_FAILED
                    and result.error is None
                ):
                    raise ValueError("confirmed_failed 必须提供包含 ToolError 的 ToolResult")

                content = result.error.message if result.error is not None else result.content
                if content is None:
                    raise ValueError("人工核对结果必须包含文本内容")
                try:
                    output_size = len(content.encode("utf-8"))
                except UnicodeEncodeError as error:
                    raise ValueError("人工核对结果不是有效的 UTF-8 文本") from error
                if output_size > state.budget.max_tool_output_bytes:
                    raise ValueError("人工核对结果超过 max_tool_output_bytes 限制")

                tool_message = Message(
                    role=MessageRole.TOOL,
                    content=content,
                    name=invocation.name,
                    tool_call_id=tool_call_id,
                    is_error=result.error is not None,
                    created_at=timestamp,
                )
                sequence_row = connection.execute(
                    """
                    SELECT COALESCE(MAX(sequence), 0) AS sequence
                    FROM session_messages
                    WHERE session_id = ?
                    """,
                    (str(state.session_id),),
                ).fetchone()
                stored_messages = self._append_messages_in_transaction(
                    connection,
                    state.session_id,
                    run_id,
                    (tool_message,),
                    expected_session_sequence=int(sequence_row["sequence"]),
                )
                stored_message = stored_messages[0]
                result_draft = ToolInvocationResultDraft(
                    tool_call_id=tool_call_id,
                    result_message_id=tool_message.id,
                    result=result,
                    finished_at=timestamp,
                )
                self._complete_tool_invocations_in_transaction(
                    connection,
                    run_id,
                    (result_draft,),
                    (tool_message,),
                )
            else:
                connection.execute(
                    """
                    UPDATE tool_invocations
                    SET status = ?, finished_at = ?
                    WHERE run_id = ? AND tool_call_id = ? AND status = ?
                    """,
                    (
                        ToolInvocationStatus.NOT_EXECUTED.value,
                        timestamp.isoformat(),
                        str(run_id),
                        str(tool_call_id),
                        ToolInvocationStatus.EXECUTING.value,
                    ),
                )

            next_state = state.record_tool_reconciliation(
                at=timestamp,
                result_message_sequence=(
                    stored_message.sequence if stored_message is not None else None
                ),
            )
            self._validate_next_revision(next_state, expected_revision)
            self._check_run_revision(run_row, next_state, expected_revision)
            self._check_message_cursor(connection, next_state)
            connection.execute(
                """
                UPDATE runtime_runs
                SET revision = ?, status = ?, payload_json = ?
                WHERE run_id = ? AND revision = ?
                """,
                (
                    next_state.revision,
                    next_state.status.value,
                    next_state.model_dump_json(),
                    str(run_id),
                    expected_revision,
                ),
            )

            reconciliation_event = RuntimeEventDraft(
                run_id=run_id,
                session_id=state.session_id,
                type=RuntimeEventType.TOOL_CALL_RECONCILED,
                created_at=timestamp,
                state_revision=next_state.revision,
                data=ToolCallReconciledData(
                    tool_call_id=tool_call_id,
                    name=invocation.name,
                    outcome=outcome,
                    reviewer_id=reviewer_id,
                    evidence_summary=evidence_summary,
                    result_message_id=(
                        stored_message.message.id if stored_message is not None else None
                    ),
                ),
            )
            events = [reconciliation_event]
            if result is not None and stored_message is not None:
                if result.error is None:
                    events.append(
                        RuntimeEventDraft(
                            run_id=run_id,
                            session_id=state.session_id,
                            type=RuntimeEventType.TOOL_CALL_COMPLETED,
                            created_at=timestamp,
                            state_revision=next_state.revision,
                            data=ToolCallCompletedData(
                                tool_call_id=tool_call_id,
                                result_message_id=stored_message.message.id,
                                name=invocation.name,
                            ),
                        )
                    )
                else:
                    events.append(
                        RuntimeEventDraft(
                            run_id=run_id,
                            session_id=state.session_id,
                            type=RuntimeEventType.TOOL_CALL_FAILED,
                            created_at=timestamp,
                            state_revision=next_state.revision,
                            data=ToolCallFailedData(
                                tool_call_id=tool_call_id,
                                name=invocation.name,
                                error_code=result.error.code,
                                message=result.error.message,
                            ),
                        )
                    )
            self._event_store.append_many_in_transaction(connection, events)

        return next_state

    def mark_tool_invocation_started(
        self,
        run_id: UUID,
        tool_call_id: UUID,
        *,
        event: RuntimeEventDraft,
        at: datetime | None = None,
        allow_replay: bool = False,
        approval_id: UUID | None = None,
        approval_binding: PermissionRequestBinding | None = None,
        lease_token: UUID | None = None,
        lease_at: datetime | None = None,
    ) -> StoredToolInvocation:
        """原子记录首次执行或明确允许的安全重放开始事件。"""
        if not isinstance(run_id, UUID) or not isinstance(tool_call_id, UUID):
            raise TypeError("run_id 和 tool_call_id 必须是 UUID")
        if not isinstance(event, RuntimeEventDraft):
            raise TypeError("event 必须是 RuntimeEventDraft 实例")
        if event.type != RuntimeEventType.TOOL_CALL_STARTED:
            raise ValueError("event 必须是 TOOL_CALL_STARTED")
        if not isinstance(event.data, ToolCallStartedData):
            raise ValueError("TOOL_CALL_STARTED 必须使用 ToolCallStartedData")
        if event.run_id != run_id or event.data.tool_call_id != tool_call_id:
            raise ValueError("started 事件必须关联指定的 run_id 和 tool_call_id")

        if not isinstance(allow_replay, bool):
            raise TypeError("allow_replay 必须是布尔值")
        if (approval_id is None) != (approval_binding is None):
            raise ValueError("approval_id 和 approval_binding 必须同时提供")
        if approval_id is not None and not isinstance(approval_id, UUID):
            raise TypeError("approval_id 必须是 UUID")
        if approval_binding is not None and not isinstance(
            approval_binding, PermissionRequestBinding
        ):
            raise TypeError("approval_binding 必须是 PermissionRequestBinding")
        timestamp = normalize_utc_timestamp(at or event.created_at, "at")
        if timestamp != event.created_at:
            raise ValueError("started_at 必须与 TOOL_CALL_STARTED 事件时间一致")
        with self._event_store.transaction() as connection:
            self._check_run_lease_in_transaction(
                connection,
                run_id,
                lease_token,
                at=lease_at,
            )
            run_row = self._get_run_row(connection, run_id)
            if run_row is None:
                raise RunNotFoundError(f"run_id={run_id} 不存在")
            if run_row["status"] != RunStatus.RUNNING.value:
                raise RunConflictError("只有 running 状态的任务才能启动工具调用")
            if event.session_id != UUID(run_row["session_id"]):
                raise RunConflictError("started 事件必须属于运行任务的会话")
            if event.state_revision is not None and event.state_revision != int(
                run_row["revision"]
            ):
                raise RunConflictError("started 事件引用了过期的运行状态 revision")

            row = connection.execute(
                """
                SELECT * FROM tool_invocations
                WHERE run_id = ? AND tool_call_id = ?
                """,
                (str(run_id), str(tool_call_id)),
            ).fetchone()
            if row is None:
                raise ToolInvocationConflictError(
                    f"run_id={run_id} 的工具调用 {tool_call_id} 尚未准备"
                )
            invocation = self._stored_tool_invocation(row)
            if invocation.name != event.data.name:
                raise ToolInvocationConflictError("started 事件中的工具名称与调用记录不一致")
            if invocation.status in {
                ToolInvocationStatus.PREPARED,
                ToolInvocationStatus.NOT_EXECUTED,
            }:
                expected_status = invocation.status
            elif (
                allow_replay
                and invocation.status == ToolInvocationStatus.EXECUTING
                and invocation.replay_safe
            ):
                expected_status = ToolInvocationStatus.EXECUTING
            else:
                raise ToolInvocationConflictError(
                    f"工具调用 {tool_call_id} 不能从 {invocation.status.value} 启动"
                )
            if timestamp < invocation.created_at:
                raise ValueError("工具开始时间不能早于调用记录创建时间")
            if invocation.started_at is not None and timestamp < invocation.started_at:
                raise ValueError("重放开始时间不能早于上一次工具开始时间")

            approval_row = connection.execute(
                """
                SELECT * FROM tool_approvals
                WHERE run_id = ? AND tool_call_id = ?
                """,
                (str(run_id), str(tool_call_id)),
            ).fetchone()
            if approval_row is None:
                if approval_id is not None or approval_binding is not None:
                    raise ToolApprovalConflictError("当前工具调用没有可消费的审批请求")
            else:
                if approval_id is None or approval_binding is None:
                    raise ToolApprovalConflictError(
                        "该工具调用存在审批请求，执行前必须提供审批凭据"
                    )
                approval = self._stored_tool_approval(approval_row)
                if approval.approval_id != approval_id:
                    raise ToolApprovalConflictError("审批 ID 与当前工具调用的审批请求不一致")
                if (
                    approval_binding.run_id != run_id
                    or approval_binding.tool_call_id != tool_call_id
                    or approval_binding.tool_name != invocation.name
                    or approval_binding.arguments_sha256 != invocation.arguments_sha256
                    or approval_binding != approval.binding
                ):
                    raise ToolApprovalConflictError("审批绑定与即将执行的工具调用不一致")
                if approval.status != ToolApprovalStatus.APPROVED:
                    raise ToolApprovalConflictError("只有已批准的审批请求才能授权工具执行")
                if approval.consumed_at is not None:
                    raise ToolApprovalConflictError("审批凭据已经消费，不能重复使用")
                if approval.resolved_at is None or timestamp < approval.resolved_at:
                    raise ToolApprovalConflictError("工具执行时间不能早于审批决策时间")
                updated_approval = connection.execute(
                    """
                    UPDATE tool_approvals
                    SET consumed_at = ?
                    WHERE approval_id = ? AND status = ? AND consumed_at IS NULL
                    """,
                    (
                        timestamp.isoformat(timespec="microseconds"),
                        str(approval_id),
                        ToolApprovalStatus.APPROVED.value,
                    ),
                )
                if updated_approval.rowcount != 1:
                    raise ToolApprovalConflictError("审批凭据已被其他执行请求消费")

            connection.execute(
                """
                UPDATE tool_invocations
                SET status = ?, started_at = ?, finished_at = NULL
                WHERE run_id = ? AND tool_call_id = ? AND status = ?
                """,
                (
                    ToolInvocationStatus.EXECUTING.value,
                    timestamp.isoformat(),
                    str(run_id),
                    str(tool_call_id),
                    expected_status.value,
                ),
            )
            self._event_store.append_many_in_transaction(connection, (event,))
            updated = connection.execute(
                """
                SELECT * FROM tool_invocations
                WHERE run_id = ? AND tool_call_id = ?
                """,
                (str(run_id), str(tool_call_id)),
            ).fetchone()
        return self._stored_tool_invocation(updated)

    def _insert_tool_invocations_in_transaction(
        self,
        connection: sqlite3.Connection,
        run_id: UUID,
        drafts: tuple[ToolInvocationDraft, ...],
    ) -> None:
        """验证 assistant 消息中的原始调用，并插入 prepared 记录。"""
        for draft in drafts:
            message_row = connection.execute(
                """
                SELECT run_id, payload_json FROM session_messages
                WHERE message_id = ?
                """,
                (str(draft.assistant_message_id),),
            ).fetchone()
            if message_row is None or message_row["run_id"] != str(run_id):
                raise ToolInvocationConflictError(
                    "工具调用记录必须引用同一运行中已持久化的 assistant 消息"
                )
            assistant_message = Message.model_validate_json(message_row["payload_json"])
            if assistant_message.role != MessageRole.ASSISTANT:
                raise ToolInvocationConflictError("工具调用记录只能引用 assistant 消息")
            if draft.call_index >= len(assistant_message.tool_calls):
                raise ToolInvocationConflictError("工具调用顺序超出 assistant 消息的调用数量")
            call = assistant_message.tool_calls[draft.call_index]
            if call.id != draft.tool_call_id:
                raise ToolInvocationConflictError(
                    "工具调用顺序与 assistant 消息中的 ToolCall 不一致"
                )
            if call.name != draft.name or _tool_arguments_sha256(call) != draft.arguments_sha256:
                raise ToolInvocationConflictError(
                    "工具调用记录与 assistant 消息中的参数不一致"
                )

            existing = connection.execute(
                """
                SELECT 1 FROM tool_invocations
                WHERE run_id = ? AND (
                    tool_call_id = ?
                    OR (assistant_message_id = ? AND call_index = ?)
                )
                """,
                (
                    str(run_id),
                    str(draft.tool_call_id),
                    str(draft.assistant_message_id),
                    draft.call_index,
                ),
            ).fetchone()
            if existing is not None:
                raise ToolInvocationConflictError(
                    f"工具调用 {draft.tool_call_id} 或其 assistant 消息顺序已存在持久化记录"
                )

            connection.execute(
                """
                INSERT INTO tool_invocations (
                    run_id, tool_call_id, assistant_message_id, call_index, name,
                    arguments_sha256, replay_safe, status, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(run_id),
                    str(draft.tool_call_id),
                    str(draft.assistant_message_id),
                    draft.call_index,
                    draft.name,
                    draft.arguments_sha256,
                    int(draft.replay_safe),
                    ToolInvocationStatus.PREPARED.value,
                    draft.created_at.isoformat(timespec="microseconds"),
                ),
            )


    def _insert_tool_approvals_in_transaction(
        self,
        connection: sqlite3.Connection,
        previous_state: RunState,
        state: RunState,
        drafts: tuple[ToolApprovalDraft, ...],
    ) -> None:
        """验证待审批调用的原始参数，并将请求绑定写入审批账本。"""
        previous_pending = set(previous_state.pending_approvals)
        current_pending = set(state.pending_approvals)
        added_call_ids = current_pending - previous_pending
        draft_call_ids = {draft.binding.tool_call_id for draft in drafts}
        if added_call_ids != draft_call_ids:
            raise ToolApprovalConflictError(
                "RunState 新增的待审批调用必须与本次创建的审批请求一一对应"
            )
        if not drafts:
            return
        if state.status != RunStatus.WAITING_FOR_APPROVAL:
            raise ToolApprovalConflictError("创建审批请求时运行必须处于 waiting_for_approval")
        for draft in drafts:
            binding = draft.binding
            if binding.run_id != state.run_id:
                raise ToolApprovalConflictError("审批绑定必须属于当前运行")
            if binding.tool_call_id not in current_pending:
                raise ToolApprovalConflictError("审批绑定的工具调用必须保留在 pending_approvals 中")
            if binding.tool_call_id in previous_pending:
                raise ToolApprovalConflictError("同一工具调用不能重复创建审批请求")

            invocation_row = connection.execute(
                """
                SELECT * FROM tool_invocations
                WHERE run_id = ? AND tool_call_id = ?
                """,
                (str(state.run_id), str(binding.tool_call_id)),
            ).fetchone()
            if invocation_row is None:
                raise ToolApprovalConflictError("审批请求必须引用已持久化的工具调用")
            invocation = self._stored_tool_invocation(invocation_row)
            if invocation.status != ToolInvocationStatus.PREPARED:
                raise ToolApprovalConflictError("只有尚未执行的 prepared 工具调用才能等待审批")
            if draft.created_at < invocation.created_at:
                raise ToolApprovalConflictError("审批请求创建时间不能早于原始工具调用")
            if (
                invocation.name != binding.tool_name
                or invocation.arguments_sha256 != binding.arguments_sha256
            ):
                raise ToolApprovalConflictError("审批绑定与原始工具调用名称或参数摘要不一致")

            existing = connection.execute(
                """
                SELECT 1 FROM tool_approvals
                WHERE approval_id = ? OR (run_id = ? AND tool_call_id = ?)
                """,
                (str(draft.approval_id), str(state.run_id), str(binding.tool_call_id)),
            ).fetchone()
            if existing is not None:
                raise ToolApprovalConflictError("该审批请求或工具调用已经存在审批记录")

            connection.execute(
                """
                INSERT INTO tool_approvals (
                    approval_id, run_id, tool_call_id, binding_json,
                    status, created_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    str(draft.approval_id),
                    str(state.run_id),
                    str(binding.tool_call_id),
                    binding.model_dump_json(),
                    ToolApprovalStatus.PENDING.value,
                    draft.created_at.isoformat(timespec="microseconds"),
                ),
            )

    def _resolve_tool_approvals_in_transaction(
        self,
        connection: sqlite3.Connection,
        previous_state: RunState,
        state: RunState,
        drafts: tuple[ToolApprovalResolutionDraft, ...],
        event_data_by_id: Mapping[UUID, ToolApprovalResolvedData],
    ) -> None:
        """将审批请求改为一次性 approved/rejected 决策，并核对状态迁移。"""
        removed_call_ids = set(previous_state.pending_approvals) - set(state.pending_approvals)
        resolution_call_ids: set[UUID] = set()
        for draft in drafts:
            row = connection.execute(
                """
                SELECT * FROM tool_approvals
                WHERE approval_id = ? AND run_id = ?
                """,
                (str(draft.approval_id), str(state.run_id)),
            ).fetchone()
            if row is None:
                raise ToolApprovalConflictError("审批请求不存在或不属于当前运行")
            approval = self._stored_tool_approval(row)
            if approval.status != ToolApprovalStatus.PENDING:
                raise ToolApprovalConflictError("审批请求已经处理，不能重复决策")
            tool_call_id = approval.binding.tool_call_id
            event_data = event_data_by_id[draft.approval_id]
            if (
                event_data.tool_call_id != tool_call_id
                or event_data.policy_id != approval.binding.policy_id
                or event_data.policy_version != approval.binding.policy_version
            ):
                raise ToolApprovalConflictError("审批决策事件与原始审批绑定不一致")
            if tool_call_id not in previous_state.pending_approvals:
                raise ToolApprovalConflictError("审批请求不属于运行当前待审批列表")
            if tool_call_id in state.pending_approvals:
                raise ToolApprovalConflictError("处理后的审批调用必须从 pending_approvals 移除")
            if draft.resolved_at < approval.created_at:
                raise ToolApprovalConflictError("审批决策时间不能早于请求创建时间")
            resolution_call_ids.add(tool_call_id)

            connection.execute(
                """
                UPDATE tool_approvals
                SET status = ?, resolved_at = ?, reviewer_id = ?
                WHERE approval_id = ? AND status = ?
                """,
                (
                    ToolApprovalStatus(draft.outcome.value).value,
                    draft.resolved_at.isoformat(timespec="microseconds"),
                    draft.reviewer_id,
                    str(draft.approval_id),
                    ToolApprovalStatus.PENDING.value,
                ),
            )

        if removed_call_ids != resolution_call_ids:
            raise ToolApprovalConflictError(
                "RunState 移除的待审批调用必须与本次持久化决策一一对应"
            )
        if drafts and state.status not in {
            RunStatus.WAITING_FOR_APPROVAL,
            RunStatus.QUEUED,
        }:
            raise ToolApprovalConflictError("处理审批后运行必须继续等待其他审批或重新排队")
        if not drafts and removed_call_ids:
            raise ToolApprovalConflictError("移除待审批调用必须同时持久化审批决策")

    def _complete_tool_invocations_in_transaction(
        self,
        connection: sqlite3.Connection,
        run_id: UUID,
        results: tuple[ToolInvocationResultDraft, ...],
        messages: tuple[Message, ...],
    ) -> None:
        """将结果记录与对应 tool 消息在当前事务中一起完成。"""
        messages_by_id = {message.id: message for message in messages}
        for draft in results:
            if draft.result.tool_call_id != draft.tool_call_id:
                raise ToolInvocationConflictError("ToolResult 的 tool_call_id 与结果记录不一致")
            result_message = messages_by_id.get(draft.result_message_id)
            if result_message is None:
                raise ToolInvocationConflictError(
                    "工具调用结果必须与同一事务写入的 tool 消息一起提交"
                )
            if (
                result_message.role != MessageRole.TOOL
                or result_message.tool_call_id != draft.tool_call_id
                or result_message.name != draft.result.name
            ):
                raise ToolInvocationConflictError("工具结果与 tool 消息的调用关联不一致")
            expected_content = (
                draft.result.error.message
                if draft.result.error is not None
                else draft.result.content
            )
            if (
                result_message.content != expected_content
                or result_message.is_error != (draft.result.error is not None)
            ):
                raise ToolInvocationConflictError("工具结果内容与 tool 消息不一致")

            row = connection.execute(
                """
                SELECT * FROM tool_invocations
                WHERE run_id = ? AND tool_call_id = ?
                """,
                (str(run_id), str(draft.tool_call_id)),
            ).fetchone()
            if row is None:
                raise ToolInvocationConflictError(
                    f"工具调用 {draft.tool_call_id} 尚未创建持久化记录"
                )
            invocation = self._stored_tool_invocation(row)
            if invocation.status not in {
                ToolInvocationStatus.PREPARED,
                ToolInvocationStatus.EXECUTING,
            }:
                raise ToolInvocationConflictError(
                    f"工具调用 {draft.tool_call_id} 已处于 {invocation.status.value}"
                )
            if invocation.name != draft.result.name:
                raise ToolInvocationConflictError("工具结果名称与调用记录不一致")
            if draft.finished_at < invocation.created_at:
                raise ValueError("工具完成时间不能早于调用记录创建时间")
            if invocation.started_at is not None and draft.finished_at < invocation.started_at:
                raise ValueError("工具完成时间不能早于实际开始时间")

            if draft.result.error is None and invocation.started_at is None:
                raise ToolInvocationConflictError(
                    "成功结果必须来自已进入 executing 阶段的工具调用"
                )
            status = (
                ToolInvocationStatus.FAILED
                if draft.result.error is not None
                else ToolInvocationStatus.SUCCEEDED
            )
            connection.execute(
                """
                UPDATE tool_invocations
                SET status = ?, finished_at = ?, result_message_id = ?, result_json = ?
                WHERE run_id = ? AND tool_call_id = ?
                """,
                (
                    status.value,
                    draft.finished_at.isoformat(),
                    str(draft.result_message_id),
                    draft.result.model_dump_json(),
                    str(run_id),
                    str(draft.tool_call_id),
                ),
            )

    @staticmethod
    def _stored_tool_invocation(row: sqlite3.Row) -> StoredToolInvocation:
        """将 SQLite 行转换为经过校验的不可变工具调用记录。"""
        result_json = row["result_json"]
        return StoredToolInvocation(
            run_id=UUID(row["run_id"]),
            tool_call_id=UUID(row["tool_call_id"]),
            assistant_message_id=UUID(row["assistant_message_id"]),
            call_index=int(row["call_index"]),
            name=row["name"],
            arguments_sha256=row["arguments_sha256"],
            replay_safe=bool(row["replay_safe"]),
            status=ToolInvocationStatus(row["status"]),
            created_at=datetime.fromisoformat(row["created_at"]),
            started_at=(
                datetime.fromisoformat(row["started_at"])
                if row["started_at"] is not None
                else None
            ),
            finished_at=(
                datetime.fromisoformat(row["finished_at"])
                if row["finished_at"] is not None
                else None
            ),
            result_message_id=(
                UUID(row["result_message_id"])
                if row["result_message_id"] is not None
                else None
            ),
            result=ToolResult.model_validate_json(result_json) if result_json else None,
        )


    @staticmethod
    def _stored_workspace_registration(
        row: sqlite3.Row,
    ) -> WorkspaceRegistrationRecord:
        """将 SQLite 行转换为经过校验的工作区登记记录。"""
        return WorkspaceRegistrationRecord(
            workspace_id=UUID(row["workspace_id"]),
            owner_id=row["owner_id"],
            name=row["name"],
            root_path=row["root_path"],
            root_device=row["root_device"],
            root_inode=row["root_inode"],
            registered_at=datetime.fromisoformat(row["registered_at"]),
            unregistered_at=(
                datetime.fromisoformat(row["unregistered_at"])
                if row["unregistered_at"] is not None
                else None
            ),
        )

    @staticmethod
    def _stored_workspace_change_review(
        row: sqlite3.Row,
    ) -> WorkspaceChangeReviewRecord:
        """将审查账本行转换为经过校验的不可变记录。"""
        return WorkspaceChangeReviewRecord(
            review_id=UUID(row["review_id"]),
            run_id=UUID(row["run_id"]),
            tool_call_id=UUID(row["tool_call_id"]),
            workspace_id=UUID(row["workspace_id"]),
            snapshot_sha256=row["snapshot_sha256"],
            verification_ready=bool(row["verification_ready"]),
            review_json=row["review_json"],
            recorded_at=datetime.fromisoformat(row["recorded_at"]),
        )

    @staticmethod
    def _stored_workspace_change_review_verification(
        row: sqlite3.Row,
    ) -> WorkspaceChangeReviewVerificationRecord:
        """将验证账本行转换为经过校验的不可变记录。"""
        return WorkspaceChangeReviewVerificationRecord(
            verification_id=UUID(row["verification_id"]),
            review_id=UUID(row["review_id"]),
            run_id=UUID(row["run_id"]),
            tool_call_id=UUID(row["tool_call_id"]),
            workspace_id=UUID(row["workspace_id"]),
            expected_snapshot_sha256=row["expected_snapshot_sha256"],
            actual_snapshot_sha256=row["actual_snapshot_sha256"],
            verifiable=bool(row["verifiable"]),
            matches=bool(row["matches"]) if row["matches"] is not None else None,
            reason=row["reason"],
            verification_json=row["verification_json"],
            recorded_at=datetime.fromisoformat(row["recorded_at"]),
        )

    @staticmethod
    def _stored_tool_approval(row: sqlite3.Row) -> StoredToolApproval:
        """将 SQLite 行转换为经过校验的不可变审批记录。"""
        run_id = UUID(row["run_id"])
        tool_call_id = UUID(row["tool_call_id"])
        binding = PermissionRequestBinding.model_validate_json(row["binding_json"])
        if binding.run_id != run_id or binding.tool_call_id != tool_call_id:
            raise ToolApprovalConflictError("审批记录行与 JSON 绑定的运行或调用 ID 不一致")
        return StoredToolApproval(
            approval_id=UUID(row["approval_id"]),
            binding=binding,
            status=ToolApprovalStatus(row["status"]),
            created_at=datetime.fromisoformat(row["created_at"]),
            resolved_at=(
                datetime.fromisoformat(row["resolved_at"])
                if row["resolved_at"] is not None
                else None
            ),
            reviewer_id=row["reviewer_id"],
            consumed_at=(
                datetime.fromisoformat(row["consumed_at"])
                if row["consumed_at"] is not None
                else None
            ),
        )


    def get_message(self, message_id: UUID) -> StoredMessage | None:
        """按全局唯一消息 ID 读取消息及其会话序号。"""
        if not isinstance(message_id, UUID):
            raise TypeError("message_id 必须是 UUID")
        with self._event_store.transaction() as connection:
            row = connection.execute(
                """
                SELECT session_id, run_id, sequence, payload_json
                FROM session_messages
                WHERE message_id = ?
                """,
                (str(message_id),),
            ).fetchone()
        return self._stored_message(row) if row is not None else None

    def list_messages(
        self,
        session_id: UUID,
        *,
        after_sequence: int = 0,
        limit: int = 100,
        run_id: UUID | None = None,
        through_sequence: int | None = None,
    ) -> tuple[StoredMessage, ...]:
        """按会话序号读取消息；可选限制运行归属和最大消息游标。"""
        if not isinstance(session_id, UUID):
            raise TypeError("session_id 必须是 UUID")
        self._validate_non_negative_integer(after_sequence, "after_sequence")
        self._validate_page_size(limit)
        if run_id is not None and not isinstance(run_id, UUID):
            raise TypeError("run_id 必须是 UUID 或 None")
        if through_sequence is not None:
            self._validate_non_negative_integer(through_sequence, "through_sequence")

        query = (
            "SELECT session_id, run_id, sequence, payload_json "
            "FROM session_messages WHERE session_id = ? AND sequence > ?"
        )
        parameters: list[object] = [str(session_id), after_sequence]
        if run_id is not None:
            query += " AND run_id = ?"
            parameters.append(str(run_id))
        if through_sequence is not None:
            query += " AND sequence <= ?"
            parameters.append(through_sequence)
        query += " ORDER BY sequence ASC LIMIT ?"
        parameters.append(limit)

        with self._event_store.transaction() as connection:
            rows = connection.execute(query, tuple(parameters)).fetchall()
        return tuple(self._stored_message(row) for row in rows)

    def latest_message_sequence(self, session_id: UUID) -> int:
        """返回会话当前最大的消息序号；空会话返回 0。"""
        if not isinstance(session_id, UUID):
            raise TypeError("session_id 必须是 UUID")
        with self._event_store.transaction() as connection:
            row = connection.execute(
                """
                SELECT COALESCE(MAX(sequence), 0) AS sequence
                FROM session_messages
                WHERE session_id = ?
                """,
                (str(session_id),),
            ).fetchone()
        return int(row["sequence"])

    def commit_run_update(
        self,
        state: RunState,
        *,
        expected_revision: int,
        messages: Iterable[Message] = (),
        events: Iterable[RuntimeEventDraft] = (),
        tool_invocations: Iterable[ToolInvocationDraft] = (),
        tool_invocation_results: Iterable[ToolInvocationResultDraft] = (),
        tool_approvals: Iterable[ToolApprovalDraft] = (),
        tool_approval_resolutions: Iterable[ToolApprovalResolutionDraft] = (),
        expected_session_sequence: int | None = None,
        lease_token: UUID | None = None,
        lease_at: datetime | None = None,
    ) -> tuple[RunState, tuple[StoredMessage, ...], tuple[RuntimeEvent, ...]]:
        """原子提交新状态、消息、事件和 Outbox，适用于运行时检查点。

        state.revision 必须等于 expected_revision + 1。仓储会将本次运行最新
        的会话消息序号写入 message_cursor，并在同一事务中追加事件和 Outbox。
        """
        self._validate_next_revision(state, expected_revision)
        message_items = tuple(messages)
        event_items = tuple(events)
        invocation_items = tuple(tool_invocations)
        invocation_result_items = tuple(tool_invocation_results)
        approval_items = tuple(tool_approvals)
        approval_resolution_items = tuple(tool_approval_resolutions)
        if any(not isinstance(message, Message) for message in message_items):
            raise TypeError("messages 中的每一项都必须是 Message")
        self._validate_unique_message_ids(message_items)
        self._validate_optional_sequence(expected_session_sequence)

        if any(not isinstance(event, RuntimeEventDraft) for event in event_items):
            raise TypeError("events 中的每一项都必须是 RuntimeEventDraft")
        for event in event_items:
            if event.run_id != state.run_id or event.session_id != state.session_id:
                raise ValueError("事件必须属于正在提交的 run_id 和 session_id")
            if event.state_revision is not None and event.state_revision != state.revision:
                raise ValueError("事件 state_revision 必须与本次提交的 RunState revision 一致")
        approval_required_events = {
            event.data.approval_id: event.data
            for event in event_items
            if event.type == RuntimeEventType.TOOL_APPROVAL_REQUIRED
            and isinstance(event.data, ToolApprovalRequiredData)
        }
        approval_resolved_events = {
            event.data.approval_id: event.data
            for event in event_items
            if event.type == RuntimeEventType.TOOL_APPROVAL_RESOLVED
            and isinstance(event.data, ToolApprovalResolvedData)
        }
        if any(not isinstance(item, ToolInvocationDraft) for item in invocation_items):
            raise TypeError("tool_invocations 中的每一项都必须是 ToolInvocationDraft")
        if any(
            not isinstance(item, ToolInvocationResultDraft)
            for item in invocation_result_items
        ):
            raise TypeError(
                "tool_invocation_results 中的每一项都必须是 ToolInvocationResultDraft"
            )
        if any(not isinstance(item, ToolApprovalDraft) for item in approval_items):
            raise TypeError("tool_approvals 中的每一项都必须是 ToolApprovalDraft")
        if any(
            not isinstance(item, ToolApprovalResolutionDraft)
            for item in approval_resolution_items
        ):
            raise TypeError(
                "tool_approval_resolutions 中的每一项都必须是 ToolApprovalResolutionDraft"
            )
        approval_ids = [item.approval_id for item in approval_items]
        resolution_ids = [item.approval_id for item in approval_resolution_items]
        if len(approval_ids) != len(set(approval_ids)):
            raise ValueError("同一事务不能创建重复的审批请求")
        if len(resolution_ids) != len(set(resolution_ids)):
            raise ValueError("同一事务不能重复处理同一个审批请求")
        if set(approval_ids) & set(resolution_ids):
            raise ValueError("同一事务不能同时创建和处理同一个审批请求")
        draft_ids = [item.tool_call_id for item in invocation_items]
        draft_positions = [
            (item.assistant_message_id, item.call_index)
            for item in invocation_items
        ]
        result_ids = [item.tool_call_id for item in invocation_result_items]
        if len(draft_positions) != len(set(draft_positions)):
            raise ValueError("同一 assistant 消息中的工具调用顺序不能重复")
        if len(draft_ids) != len(set(draft_ids)) or len(result_ids) != len(set(result_ids)):
            raise ValueError("同一批工具调用记录不能包含重复 ToolCall ID")
        if set(draft_ids) & set(result_ids):
            raise ValueError("同一事务不能同时创建和完成同一条工具调用记录")
        if (
            len(approval_required_events) != len(approval_items)
            or set(approval_required_events) != set(approval_ids)
        ):
            raise ToolApprovalConflictError(
                "审批请求草稿必须与 tool.approval_required 事件一一对应"
            )
        if (
            len(approval_resolved_events) != len(approval_resolution_items)
            or set(approval_resolved_events) != set(resolution_ids)
        ):
            raise ToolApprovalConflictError(
                "审批决策草稿必须与 tool.approval_resolved 事件一一对应"
            )
        for draft in approval_items:
            event_data = approval_required_events[draft.approval_id]
            if (
                event_data.tool_call_id != draft.binding.tool_call_id
                or event_data.name != draft.binding.tool_name
            ):
                raise ToolApprovalConflictError("审批请求事件必须与审批绑定的工具调用一致")
        for draft in approval_resolution_items:
            event_data = approval_resolved_events[draft.approval_id]
            if (
                event_data.outcome != draft.outcome
                or event_data.reviewer_id != draft.reviewer_id
            ):
                raise ToolApprovalConflictError("审批决策事件必须与持久化决策一致")

        with self._event_store.transaction() as connection:
            row = self._get_run_row(connection, state.run_id)
            if row is None:
                raise RunNotFoundError(f"run_id={state.run_id} 不存在")
            previous_state = RunState.model_validate_json(row["payload_json"])
            # 审批等待期间 Worker 已释放运行租约。仅允许一个纯审批决策事务
            # 在确认旧租约已失效后提交；不能借此绕过其他运行状态的 fencing。
            unleased_approval_resolution = (
                lease_token is None
                and previous_state.status == RunStatus.WAITING_FOR_APPROVAL
                and state.status in {
                    RunStatus.WAITING_FOR_APPROVAL,
                    RunStatus.QUEUED,
                }
                and bool(approval_resolution_items)
                and not message_items
                and not invocation_items
                and not invocation_result_items
                and not approval_items
            )
            self._check_run_lease_in_transaction(
                connection,
                state.run_id,
                lease_token,
                at=lease_at,
                allow_expired=(
                    (
                        previous_state.status == RunStatus.INTERRUPTED
                        and state.status == RunStatus.QUEUED
                    )
                    or unleased_approval_resolution
                ),
            )
            self._check_run_revision(row, state, expected_revision)
            if (
                state.tool_call_count - previous_state.tool_call_count
                != len(invocation_items)
            ):
                raise ToolInvocationConflictError(
                    "tool_call_count 增量必须与本次创建的工具调用记录数量一致"
                )
            if (
                state.tool_result_count - previous_state.tool_result_count
                != len(invocation_result_items)
            ):
                raise ToolInvocationConflictError(
                    "tool_result_count 增量必须与本次完成的工具调用记录数量一致"
                )

            stored_messages = self._append_messages_in_transaction(
                connection,
                state.session_id,
                state.run_id,
                message_items,
                expected_session_sequence=expected_session_sequence,
            )
            self._insert_tool_invocations_in_transaction(
                connection,
                state.run_id,
                invocation_items,
            )
            self._insert_tool_approvals_in_transaction(
                connection,
                previous_state,
                state,
                approval_items,
            )
            self._resolve_tool_approvals_in_transaction(
                connection,
                previous_state,
                state,
                approval_resolution_items,
                approval_resolved_events,
            )
            pending_approval_rows = connection.execute(
                """
                SELECT tool_call_id FROM tool_approvals
                WHERE run_id = ? AND status = ?
                """,
                (str(state.run_id), ToolApprovalStatus.PENDING.value),
            ).fetchall()
            stored_pending_call_ids = {UUID(row["tool_call_id"]) for row in pending_approval_rows}
            if stored_pending_call_ids != set(state.pending_approvals):
                raise ToolApprovalConflictError(
                    "RunState.pending_approvals 必须与 SQLite 中的 pending 审批记录完全一致"
                )
            self._complete_tool_invocations_in_transaction(
                connection,
                state.run_id,
                invocation_result_items,
                message_items,
            )

            run_cursor_row = connection.execute(
                """
                SELECT COALESCE(MAX(sequence), 0) AS sequence
                FROM session_messages
                WHERE run_id = ?
                """,
                (str(state.run_id),),
            ).fetchone()
            latest_run_sequence = int(run_cursor_row["sequence"])
            if state.message_cursor > latest_run_sequence:
                raise RuntimeStoreError("RunState.message_cursor 指向不存在的消息")

            state_data = state.model_dump(mode="python")
            state_data["message_cursor"] = latest_run_sequence
            committed_state = RunState.model_validate(state_data)

            connection.execute(
                """
                UPDATE runtime_runs
                SET revision = ?, status = ?, payload_json = ?
                WHERE run_id = ? AND revision = ?
                """,
                (
                    committed_state.revision,
                    committed_state.status.value,
                    committed_state.model_dump_json(),
                    str(committed_state.run_id),
                    expected_revision,
                ),
            )
            stored_events = self._event_store.append_many_in_transaction(
                connection,
                event_items,
            )

            return committed_state, stored_messages, stored_events

    @staticmethod
    def _insert_run(connection: sqlite3.Connection, state: RunState) -> None:
        """在调用方事务中插入初始运行状态。"""
        connection.execute(
            """
            INSERT INTO runtime_runs (run_id, session_id, revision, status, payload_json)
            VALUES (?, ?, ?, ?, ?)
            """,
            (
                str(state.run_id),
                str(state.session_id),
                state.revision,
                state.status.value,
                state.model_dump_json(),
            ),
        )

    @staticmethod
    def _get_run_row(connection: sqlite3.Connection, run_id: UUID) -> sqlite3.Row | None:
        return connection.execute(
            """
            SELECT session_id, revision, status, payload_json
            FROM runtime_runs
            WHERE run_id = ?
            """,
            (str(run_id),),
        ).fetchone()

    @staticmethod
    def _check_run_revision(
        row: sqlite3.Row,
        state: RunState,
        expected_revision: int,
    ) -> None:
        """检查运行归属和旧 revision，避免跨会话写入或丢失更新。"""
        if row["session_id"] != str(state.session_id):
            raise RunConflictError("run_id 不能更换所属 session_id")
        if int(row["revision"]) != expected_revision:
            raise RunConflictError(
                f"运行状态 revision 冲突：期望 {expected_revision}，"
                f"实际为 {row['revision']}"
            )

    @staticmethod
    def _validate_next_revision(state: RunState, expected_revision: int) -> None:
        if not isinstance(state, RunState):
            raise TypeError("state 必须是 RunState 实例")
        SQLiteRuntimeStore._validate_non_negative_integer(
            expected_revision,
            "expected_revision",
        )
        if state.revision != expected_revision + 1:
            raise ValueError("新 RunState.revision 必须等于 expected_revision + 1")

    @staticmethod
    def _check_message_cursor(connection: sqlite3.Connection, state: RunState) -> None:
        """拒绝把运行游标推进到尚未持久化的会话消息位置。"""
        row = connection.execute(
            """
            SELECT COALESCE(MAX(sequence), 0) AS sequence
            FROM session_messages
            WHERE run_id = ?
            """,
            (str(state.run_id),),
        ).fetchone()
        if state.message_cursor > int(row["sequence"]):
            raise RuntimeStoreError("RunState.message_cursor 指向不存在的消息")

    def _append_messages_in_transaction(
        self,
        connection: sqlite3.Connection,
        session_id: UUID,
        run_id: UUID,
        messages: tuple[Message, ...],
        *,
        expected_session_sequence: int | None,
    ) -> tuple[StoredMessage, ...]:
        """在现有事务中写入消息；由 BEGIN IMMEDIATE 串行分配会话序号。"""
        run_row = self._get_run_row(connection, run_id)
        if run_row is None:
            raise RunNotFoundError(f"run_id={run_id} 不存在")
        if run_row["session_id"] != str(session_id):
            raise RunConflictError("消息的 session_id 必须与运行所属会话一致")

        existing_by_id: dict[UUID, StoredMessage] = {}
        for message in messages:
            row = connection.execute(
                """
                SELECT session_id, run_id, sequence, payload_json
                FROM session_messages
                WHERE message_id = ?
                """,
                (str(message.id),),
            ).fetchone()
            if row is None:
                continue
            existing = self._stored_message(row)
            if (
                existing.session_id != session_id
                or existing.run_id != run_id
                or existing.message != message
            ):
                raise MessageConflictError(
                    f"message_id={message.id} 已存在，但内容或运行归属不一致"
                )
            existing_by_id[message.id] = existing

        sequence_row = connection.execute(
            """
            SELECT COALESCE(MAX(sequence), 0) AS sequence
            FROM session_messages
            WHERE session_id = ?
            """,
            (str(session_id),),
        ).fetchone()
        sequence = int(sequence_row["sequence"])

        # 幂等重试即使携带旧游标也可返回原记录；只要批次包含新消息，就必须 CAS。
        if (
            expected_session_sequence is not None
            and sequence != expected_session_sequence
            and len(existing_by_id) != len(messages)
        ):
            raise MessageSequenceConflictError(
                f"会话消息序号冲突：期望 {expected_session_sequence}，实际为 {sequence}"
            )

        stored: list[StoredMessage] = []
        for message in messages:
            existing = existing_by_id.get(message.id)
            if existing is not None:
                stored.append(existing)
                continue

            sequence += 1
            connection.execute(
                """
                INSERT INTO session_messages (
                    session_id, sequence, message_id, run_id, created_at, payload_json
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    str(session_id),
                    sequence,
                    str(message.id),
                    str(run_id),
                    message.created_at.isoformat(timespec="microseconds"),
                    message.model_dump_json(),
                ),
            )
            stored.append(
                StoredMessage(
                    session_id=session_id,
                    run_id=run_id,
                    sequence=sequence,
                    message=message,
                )
            )

        return tuple(stored)

    @staticmethod
    def _stored_message(row: sqlite3.Row) -> StoredMessage:
        return StoredMessage(
            session_id=UUID(row["session_id"]),
            run_id=UUID(row["run_id"]),
            sequence=int(row["sequence"]),
            message=Message.model_validate_json(row["payload_json"]),
        )

    @staticmethod
    def _validate_unique_message_ids(messages: tuple[Message, ...]) -> None:
        ids = [message.id for message in messages]
        if len(ids) != len(set(ids)):
            raise ValueError("同一批消息不能包含重复的 message ID")

    @staticmethod
    def _validate_optional_sequence(value: int | None) -> None:
        if value is not None:
            SQLiteRuntimeStore._validate_non_negative_integer(
                value,
                "expected_session_sequence",
            )

    @staticmethod
    def _validate_non_negative_integer(value: int, field_name: str) -> None:
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ValueError(f"{field_name} 必须是非负整数")

    @staticmethod
    def _validate_page_size(value: int) -> None:
        if isinstance(value, bool) or not isinstance(value, int):
            raise TypeError("limit 必须是整数")
        if not 1 <= value <= SQLiteRuntimeStore._MAX_MESSAGE_PAGE_SIZE:
            raise ValueError(f"limit 必须在 1 到 {SQLiteRuntimeStore._MAX_MESSAGE_PAGE_SIZE} 之间")
