"""确定性权限策略、默认拒绝和审批请求绑定测试。"""

from datetime import UTC, datetime
from uuid import uuid4

import pytest
from pydantic import ValidationError

from forge.models import RunBudget, RunState, RunStatus, ToolCall
from forge.security import (
    PermissionAction,
    PermissionDecision,
    PermissionEngine,
    PermissionPolicy,
    PermissionRequestBinding,
    PermissionRule,
)
from forge.tools import ToolDefinition

NOW = datetime(2026, 12, 14, 14, 0, tzinfo=UTC)


def make_state() -> RunState:
    """创建正在执行且具有明确资源预算的运行状态。"""
    return RunState(
        session_id=uuid4(),
        status=RunStatus.RUNNING,
        budget=RunBudget(
            max_model_steps=5,
            max_runtime_seconds=60,
            max_tool_calls=10,
            max_concurrent_tools=2,
            max_tool_output_bytes=4096,
        ),
        created_at=NOW,
        updated_at=NOW,
        started_at=NOW,
    )


def make_tool(name: str = "workspace.write_file", *, read_only: bool = False) -> ToolDefinition:
    """创建不携带执行函数的工具契约。"""
    return ToolDefinition(
        name=name,
        description="测试工具",
        parameters={"type": "object", "properties": {}, "additionalProperties": False},
        read_only=read_only,
    )


def make_call(
    name: str = "workspace.write_file",
    *,
    arguments: dict | None = None,
    call_id=None,
) -> ToolCall:
    """创建具有稳定调用 ID 的测试工具请求。"""
    return ToolCall(
        id=call_id or uuid4(),
        name=name,
        arguments=arguments if arguments is not None else {"path": "src/main.py", "content": "x"},
    )


def test_permission_engine_defaults_to_deny_for_unlisted_tools() -> None:
    engine = PermissionEngine(PermissionPolicy())
    decision = engine.evaluate(make_state(), make_tool(read_only=True), make_call())

    assert decision.action == PermissionAction.DENY
    assert decision.approval_binding is None
    assert decision.policy_version == 1
    assert "默认" in decision.reason


def test_permission_engine_requires_explicit_rule_even_for_read_only_tools() -> None:
    engine = PermissionEngine(PermissionPolicy())
    tool = make_tool("workspace.search", read_only=True)
    call = make_call("workspace.search", arguments={"query": "needle"})

    decision = engine.evaluate(make_state(), tool, call)

    assert decision.action == PermissionAction.DENY


def test_permission_engine_applies_explicit_allow_and_deny_rules() -> None:
    policy = PermissionPolicy(
        version=3,
        rules=(
            PermissionRule(
                tool_name="workspace.read_file",
                action=PermissionAction.ALLOW,
                reason="已授权工作区的只读文件读取",
            ),
            PermissionRule(
                tool_name="workspace.write_file",
                action=PermissionAction.DENY,
                reason="文件写入尚未开放",
            ),
        ),
    )
    engine = PermissionEngine(policy)
    state = make_state()

    allowed = engine.evaluate(
        state,
        make_tool("workspace.read_file", read_only=True),
        make_call("workspace.read_file", arguments={"path": "README.md"}),
    )
    denied = engine.evaluate(state, make_tool(), make_call())

    assert allowed.action == PermissionAction.ALLOW
    assert allowed.policy_version == 3
    assert allowed.approval_binding is None
    assert denied.action == PermissionAction.DENY
    assert denied.reason == "文件写入尚未开放"


def test_require_approval_builds_binding_to_run_call_arguments_and_policy() -> None:
    workspace_id = uuid4()
    call_id = uuid4()
    state = make_state()
    call = make_call(
        arguments={"workspace_id": str(workspace_id), "path": "src/main.py", "content": "x"},
        call_id=call_id,
    )
    engine = PermissionEngine(
        PermissionPolicy(
            version=7,
            rules=(
                PermissionRule(
                    tool_name="workspace.write_file",
                    action=PermissionAction.REQUIRE_APPROVAL,
                    reason="文件写入必须经用户审批",
                ),
            ),
        )
    )

    decision = engine.evaluate(state, make_tool(), call)
    binding = decision.approval_binding

    assert decision.action == PermissionAction.REQUIRE_APPROVAL
    assert binding is not None
    assert binding.run_id == state.run_id
    assert binding.tool_call_id == call_id
    assert binding.tool_name == call.name
    assert binding.workspace_id == workspace_id
    assert binding.policy_id == engine.policy.policy_id
    assert binding.policy_version == 7
    assert len(binding.arguments_sha256) == 64


def test_approval_binding_is_stable_for_equivalent_json_argument_order() -> None:
    state = make_state()
    call_id = uuid4()
    engine = PermissionEngine(
        PermissionPolicy(
            default_action=PermissionAction.REQUIRE_APPROVAL,
            version=2,
        )
    )
    first = make_call(
        arguments={"path": "src/main.py", "content": "x"},
        call_id=call_id,
    )
    second = make_call(
        arguments={"content": "x", "path": "src/main.py"},
        call_id=call_id,
    )

    first_binding = engine.evaluate(state, make_tool(), first).approval_binding
    second_binding = engine.evaluate(state, make_tool(), second).approval_binding

    assert first_binding is not None
    assert second_binding is not None
    assert first_binding.arguments_sha256 == second_binding.arguments_sha256


def test_approval_binding_changes_when_arguments_or_call_identity_changes() -> None:
    state = make_state()
    engine = PermissionEngine(
        PermissionPolicy(default_action=PermissionAction.REQUIRE_APPROVAL)
    )
    original = make_call(arguments={"path": "src/main.py"})
    changed_arguments = make_call(arguments={"path": "src/other.py"}, call_id=original.id)
    changed_identity = make_call(arguments={"path": "src/main.py"})

    original_binding = engine.evaluate(state, make_tool(), original).approval_binding
    changed_binding = engine.evaluate(state, make_tool(), changed_arguments).approval_binding
    identity_binding = engine.evaluate(state, make_tool(), changed_identity).approval_binding

    assert original_binding is not None
    assert changed_binding is not None
    assert identity_binding is not None
    assert original_binding.arguments_sha256 != changed_binding.arguments_sha256
    assert original_binding.tool_call_id != identity_binding.tool_call_id


def test_permission_policy_rejects_default_allow_and_duplicate_rules() -> None:
    with pytest.raises(ValidationError, match="默认权限策略不能是 allow"):
        PermissionPolicy(default_action=PermissionAction.ALLOW)
    with pytest.raises(ValidationError, match="不能为工具定义重复规则"):
        PermissionPolicy(
            rules=(
                PermissionRule(
                    tool_name="workspace.write_file",
                    action=PermissionAction.DENY,
                    reason="禁止",
                ),
                PermissionRule(
                    tool_name="workspace.write_file",
                    action=PermissionAction.ALLOW,
                    reason="允许",
                ),
            )
        )


def test_permission_decision_requires_binding_only_for_approval() -> None:
    run_id = uuid4()
    call_id = uuid4()
    policy_id = uuid4()
    binding = PermissionRequestBinding(
        run_id=run_id,
        tool_call_id=call_id,
        tool_name="workspace.write_file",
        arguments_sha256="a" * 64,
        policy_id=policy_id,
        policy_version=1,
    )

    with pytest.raises(ValidationError):
        PermissionDecision(
            run_id=run_id,
            tool_call_id=call_id,
            tool_name="workspace.write_file",
            action=PermissionAction.REQUIRE_APPROVAL,
            reason="需要审批",
            policy_id=policy_id,
            policy_version=1,
        )
    with pytest.raises(ValidationError):
        PermissionDecision(
            run_id=run_id,
            tool_call_id=call_id,
            tool_name="workspace.write_file",
            action=PermissionAction.ALLOW,
            reason="允许",
            policy_id=policy_id,
            policy_version=1,
            approval_binding=binding,
        )


def test_permission_decision_rejects_binding_for_another_tool_or_run() -> None:
    state = make_state()
    call = make_call()
    engine = PermissionEngine(
        PermissionPolicy(default_action=PermissionAction.REQUIRE_APPROVAL)
    )
    decision = engine.evaluate(state, make_tool(), call)
    assert decision.approval_binding is not None

    with pytest.raises(ValidationError, match="必须与决策的运行"):
        PermissionDecision(
            run_id=uuid4(),
            tool_call_id=call.id,
            tool_name=call.name,
            action=PermissionAction.REQUIRE_APPROVAL,
            reason=decision.reason,
            policy_id=decision.policy_id,
            policy_version=decision.policy_version,
            approval_binding=decision.approval_binding,
        )


def test_permission_engine_rejects_mismatched_tool_and_call() -> None:
    engine = PermissionEngine(PermissionPolicy())

    with pytest.raises(ValueError, match="ToolDefinition 名称必须与 ToolCall 名称一致"):
        engine.evaluate(
            make_state(),
            make_tool("workspace.read_file"),
            make_call("workspace.write_file"),
        )
