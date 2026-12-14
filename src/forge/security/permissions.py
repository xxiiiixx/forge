"""确定性的工具权限策略与审批请求绑定。"""

import hashlib
import json
from enum import StrEnum
from uuid import UUID, uuid4

from pydantic import Field, field_validator, model_validator

from forge.base import ImmutableModel
from forge.models import RunState, ToolCall
from forge.tools.registry import ToolDefinition
from forge.validation import validate_non_blank, validate_trimmed_name


class PermissionAction(StrEnum):
    """权限策略的三种明确决策。"""

    ALLOW = "allow"
    DENY = "deny"
    REQUIRE_APPROVAL = "require_approval"


class PermissionRule(ImmutableModel):
    """针对一个精确工具名称的权限规则；不支持通配符或前缀匹配。"""

    tool_name: str = Field(min_length=1, max_length=256, description="精确匹配的工具名称")
    action: PermissionAction = Field(description="命中规则后的权限决策")
    reason: str = Field(min_length=1, max_length=512, description="向审计记录解释决策原因")

    @field_validator("tool_name")
    @classmethod
    def validate_tool_name(cls, value: str) -> str:
        """工具名称必须规范化且不能包含首尾空白。"""
        return validate_trimmed_name(value)

    @field_validator("reason")
    @classmethod
    def validate_reason(cls, value: str) -> str:
        """规则原因不能只有空白字符。"""
        return validate_non_blank(value, "reason", message="权限规则原因不能为空")


class PermissionPolicy(ImmutableModel):
    """不可变的权限策略快照；默认策略不能是无条件放行。"""

    policy_id: UUID = Field(default_factory=uuid4, description="权限策略快照的唯一标识")
    version: int = Field(default=1, gt=0, strict=True, description="单调递增的策略版本")
    default_action: PermissionAction = Field(
        default=PermissionAction.DENY,
        description="没有匹配规则时采用的决策",
    )
    default_reason: str = Field(
        default="未匹配显式权限规则，按默认策略处理",
        min_length=1,
        max_length=512,
        description="默认决策的审计原因",
    )
    rules: tuple[PermissionRule, ...] = Field(
        default_factory=tuple,
        description="按工具名称精确匹配的规则",
    )

    @field_validator("default_reason")
    @classmethod
    def validate_default_reason(cls, value: str) -> str:
        """默认原因必须是可审计的非空文本。"""
        return validate_non_blank(value, "default_reason")

    @model_validator(mode="after")
    def validate_policy(self) -> "PermissionPolicy":
        """拒绝重复规则和默认 allow，避免意外扩大权限。"""
        if self.default_action == PermissionAction.ALLOW:
            raise ValueError("默认权限策略不能是 allow；必须逐个工具显式授权")
        names = [rule.tool_name for rule in self.rules]
        if len(names) != len(set(names)):
            raise ValueError("同一权限策略中不能为工具定义重复规则")
        return self


class PermissionRequestBinding(ImmutableModel):
    """将一次待审批请求绑定到运行、工具调用、参数和策略版本。

    该对象只是审批请求的不可变指纹，不代表审批已经通过，也不能单独作为授权凭据。
    """

    run_id: UUID = Field(description="所属运行任务")
    tool_call_id: UUID = Field(description="Forge 内部工具调用 ID")
    tool_name: str = Field(min_length=1, max_length=256, description="工具名称")
    arguments_sha256: str = Field(
        min_length=64,
        max_length=64,
        pattern="^[0-9a-f]{64}$",
        description="规范化 JSON 参数的 SHA-256",
    )
    workspace_id: UUID | None = Field(
        default=None,
        description="参数中可解析的工作区 ID；完整参数摘要仍是最终绑定依据",
    )
    policy_id: UUID = Field(description="作出决策时的策略快照 ID")
    policy_version: int = Field(gt=0, strict=True, description="作出决策时的策略版本")

    @field_validator("tool_name")
    @classmethod
    def validate_tool_name(cls, value: str) -> str:
        """工具名称必须规范化且不能包含首尾空白。"""
        return validate_trimmed_name(value)


class PermissionDecision(ImmutableModel):
    """权限引擎对单次工具调用给出的纯决策结果。"""

    run_id: UUID = Field(description="本次权限评估所属运行")
    tool_call_id: UUID = Field(description="本次权限评估对应的工具调用")
    tool_name: str = Field(min_length=1, max_length=256, description="本次权限评估对应的工具名称")
    action: PermissionAction = Field(description="allow、deny 或 require_approval")
    reason: str = Field(min_length=1, max_length=512, description="决策原因")
    policy_id: UUID = Field(description="作出决策时的策略快照 ID")
    policy_version: int = Field(gt=0, strict=True, description="作出决策时的策略版本")
    approval_binding: PermissionRequestBinding | None = Field(
        default=None,
        description="仅 require_approval 决策包含的请求绑定",
    )

    @field_validator("tool_name")
    @classmethod
    def validate_tool_name(cls, value: str) -> str:
        """工具名称必须规范化且不能包含首尾空白。"""
        return validate_trimmed_name(value)

    @field_validator("reason")
    @classmethod
    def validate_reason(cls, value: str) -> str:
        """决策原因必须是可审计的非空文本。"""
        return validate_non_blank(value, "reason")

    @model_validator(mode="after")
    def validate_approval_binding(self) -> "PermissionDecision":
        """审批绑定只能伴随 require_approval 决策，并且版本必须一致。"""
        if self.action == PermissionAction.REQUIRE_APPROVAL:
            if self.approval_binding is None:
                raise ValueError("require_approval 决策必须包含 approval_binding")
            if (
                self.approval_binding.run_id != self.run_id
                or self.approval_binding.tool_call_id != self.tool_call_id
                or self.approval_binding.tool_name != self.tool_name
                or self.approval_binding.policy_id != self.policy_id
                or self.approval_binding.policy_version != self.policy_version
            ):
                raise ValueError("审批绑定必须与决策的运行、调用、工具和策略快照完全一致")
        elif self.approval_binding is not None:
            raise ValueError("只有 require_approval 决策才能包含 approval_binding")
        return self


class PermissionEngine:
    """按不可变策略快照执行确定性的工具权限评估。

    本组件不执行工具、不访问数据库，也不验证审批人身份或消费审批凭据。
    宿主必须将待审批请求持久化，并在后续审批流程中验证绑定和一次性使用。
    """

    def __init__(self, policy: PermissionPolicy) -> None:
        if not isinstance(policy, PermissionPolicy):
            raise TypeError("policy 必须是 PermissionPolicy 实例")
        self._policy = policy
        self._rules = {rule.tool_name: rule for rule in policy.rules}

    @property
    def policy(self) -> PermissionPolicy:
        """返回不可变的当前策略快照。"""
        return self._policy

    def evaluate(
        self,
        state: RunState,
        tool: ToolDefinition,
        call: ToolCall,
    ) -> PermissionDecision:
        """评估一次调用；未匹配规则时严格采用默认拒绝策略。"""
        if not isinstance(state, RunState):
            raise TypeError("state 必须是 RunState 实例")
        if not isinstance(tool, ToolDefinition):
            raise TypeError("tool 必须是 ToolDefinition 实例")
        if not isinstance(call, ToolCall):
            raise TypeError("call 必须是 ToolCall 实例")
        if tool.name != call.name:
            raise ValueError("ToolDefinition 名称必须与 ToolCall 名称一致")

        rule = self._rules.get(tool.name)
        action = rule.action if rule is not None else self._policy.default_action
        reason = rule.reason if rule is not None else self._policy.default_reason
        binding = (
            self._build_approval_binding(state, call)
            if action == PermissionAction.REQUIRE_APPROVAL
            else None
        )
        return PermissionDecision(
            run_id=state.run_id,
            tool_call_id=call.id,
            tool_name=call.name,
            action=action,
            reason=reason,
            policy_id=self._policy.policy_id,
            policy_version=self._policy.version,
            approval_binding=binding,
        )

    def _build_approval_binding(
        self,
        state: RunState,
        call: ToolCall,
    ) -> PermissionRequestBinding:
        """对规范化参数计算摘要，避免审批被复用于不同调用或参数。"""
        arguments = call.model_dump(mode="json")["arguments"]
        canonical_arguments = json.dumps(
            arguments,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )
        arguments_sha256 = hashlib.sha256(canonical_arguments.encode("utf-8")).hexdigest()
        workspace_value = arguments.get("workspace_id")
        workspace_id: UUID | None = None
        if isinstance(workspace_value, str):
            try:
                workspace_id = UUID(workspace_value)
            except ValueError:
                workspace_id = None
        return PermissionRequestBinding(
            run_id=state.run_id,
            tool_call_id=call.id,
            tool_name=call.name,
            arguments_sha256=arguments_sha256,
            workspace_id=workspace_id,
            policy_id=self._policy.policy_id,
            policy_version=self._policy.version,
        )
