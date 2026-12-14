"""统一工作区工具集的默认拒绝、运行时装配和审查账本集成测试。"""

import json
import os
import shutil
import subprocess
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from forge.events import RuntimeEventType, ToolCallStartedData
from forge.models import Message, MessageRole, RunBudget, RunState, RunStatus, ToolCall
from forge.persistence import (
    RuntimeEventDraft,
    SQLiteEventStore,
    SQLiteRuntimeStore,
    ToolInvocationDraft,
)
from forge.runtime import AgentRuntime
from forge.security import PermissionAction, PermissionEngine, PermissionPolicy, PermissionRule
from forge.workspaces import (
    WORKSPACE_APPLY_PATCH,
    WORKSPACE_GIT_DIFF,
    WORKSPACE_GIT_LOG,
    WORKSPACE_GIT_STATUS,
    WORKSPACE_READ_FILE,
    WORKSPACE_REVIEW_CHANGES,
    WORKSPACE_SEARCH,
    WORKSPACE_VERIFY_CHANGES,
    WORKSPACE_WRITE_FILE,
    WorkspaceRegistry,
    WorkspaceToolset,
)

NOW = datetime.now(UTC)
GIT = shutil.which("git")


class StubModelAdapter:
    """仅用于验证工具集能创建共享持久化仓储的 AgentRuntime。"""

    async def generate(self, messages, *, tools, **kwargs):
        raise NotImplementedError("该测试不会启动模型请求")


def make_running_state() -> RunState:
    """创建可调度工作区工具的运行状态。"""
    created_at = datetime.now(UTC)
    queued = RunState(
        session_id=uuid4(),
        budget=RunBudget(
            max_model_steps=5,
            max_runtime_seconds=60,
            max_tool_calls=20,
            max_concurrent_tools=2,
            max_tool_output_bytes=16_384,
        ),
        created_at=created_at,
        updated_at=created_at,
    )
    return queued.transition(RunStatus.RUNNING, at=created_at + timedelta(seconds=1))


def make_executing_call(
    runtime_store: SQLiteRuntimeStore,
    tool_name: str,
    arguments: dict,
) -> tuple[RunState, ToolCall]:
    """创建已持久化且进入 executing 阶段的真实 Forge 工具调用。"""
    queued = RunState(
        session_id=uuid4(),
        budget=RunBudget(
            max_model_steps=5,
            max_runtime_seconds=60,
            max_tool_calls=20,
            max_concurrent_tools=2,
            max_tool_output_bytes=16_384,
        ),
        created_at=NOW,
        updated_at=NOW,
    )
    runtime_store.create_run(queued)
    running = queued.transition(RunStatus.RUNNING, at=NOW + timedelta(seconds=1))
    running, _, _ = runtime_store.commit_run_update(
        running,
        expected_revision=queued.revision,
    )
    call = ToolCall(name=tool_name, arguments=arguments)
    assistant_message = Message(
        role=MessageRole.ASSISTANT,
        content=None,
        tool_calls=(call,),
        created_at=NOW + timedelta(seconds=2),
    )
    invocation = ToolInvocationDraft.from_call(
        call,
        assistant_message_id=assistant_message.id,
        call_index=0,
        replay_safe=True,
        created_at=NOW + timedelta(seconds=2),
    )
    prepared_state = running.record_tool_calls(1, at=NOW + timedelta(seconds=2))
    committed, _, _ = runtime_store.commit_run_update(
        prepared_state,
        expected_revision=running.revision,
        messages=(assistant_message,),
        tool_invocations=(invocation,),
        expected_session_sequence=0,
    )
    started_at = NOW + timedelta(seconds=3)
    started_event = RuntimeEventDraft(
        run_id=committed.run_id,
        session_id=committed.session_id,
        type=RuntimeEventType.TOOL_CALL_STARTED,
        data=ToolCallStartedData(tool_call_id=call.id, name=tool_name),
        created_at=started_at,
        state_revision=committed.revision,
    )
    runtime_store.mark_tool_invocation_started(
        committed.run_id,
        call.id,
        event=started_event,
        at=started_at,
    )
    return committed, call


def initialize_git_repository(root) -> None:
    """初始化不访问网络、无用户级 Git 配置的临时测试仓库。"""
    if GIT is None:
        pytest.skip("测试环境未安装 Git")
    environment = {
        **os.environ,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_TERMINAL_PROMPT": "0",
    }

    def git(*arguments: str) -> None:
        subprocess.run(
            [GIT, "-C", str(root), *arguments],
            check=True,
            capture_output=True,
            env=environment,
        )

    git("init", "--quiet")
    git("config", "user.name", "Forge Workspace Toolset Test")
    git("config", "user.email", "workspace-toolset@example.invalid")
    (root / "README.md").write_text("initial\n", encoding="utf-8")
    git("add", "README.md")
    git("commit", "--quiet", "-m", "initial commit")


@pytest.mark.asyncio
async def test_toolset_composes_all_tools_and_denies_by_default(tmp_path) -> None:
    root = tmp_path / "project"
    root.mkdir()
    (root / "README.md").write_text("Forge workspace\n", encoding="utf-8")
    workspace_registry = WorkspaceRegistry()
    workspace = workspace_registry.register(root, name="toolset-project")

    event_store = SQLiteEventStore(tmp_path / "runtime.db")
    runtime_store = SQLiteRuntimeStore(event_store)
    try:
        denied_toolset = WorkspaceToolset(workspace_registry, runtime_store)
        expected_names = {
            WORKSPACE_READ_FILE,
            WORKSPACE_SEARCH,
            WORKSPACE_WRITE_FILE,
            WORKSPACE_APPLY_PATCH,
            WORKSPACE_GIT_STATUS,
            WORKSPACE_GIT_DIFF,
            WORKSPACE_GIT_LOG,
            WORKSPACE_REVIEW_CHANGES,
            WORKSPACE_VERIFY_CHANGES,
        }
        assert {tool.name for tool in denied_toolset.definitions} == expected_names
        assert denied_toolset.tool_registry is denied_toolset.dispatcher.registry

        read_call = ToolCall(
            name=WORKSPACE_READ_FILE,
            arguments={
                "workspace_id": str(workspace.workspace_id),
                "path": "README.md",
            },
        )
        denied, = await denied_toolset.dispatcher.dispatch(
            make_running_state(),
            (read_call,),
        )
        assert denied.error is not None
        assert denied.error.code == "permission_denied"

        permission_engine = PermissionEngine(
            PermissionPolicy(
                rules=(
                    PermissionRule(
                        tool_name=WORKSPACE_READ_FILE,
                        action=PermissionAction.ALLOW,
                        reason="该主体已获准读取此工作区",
                    ),
                )
            )
        )
        allowed_toolset = WorkspaceToolset(
            workspace_registry,
            runtime_store,
            permission_engine=permission_engine,
        )
        allowed, = await allowed_toolset.dispatcher.dispatch(
            make_running_state(),
            (read_call,),
        )
        assert allowed.error is None
        assert allowed.content == "Forge workspace\n"

        write_call = ToolCall(
            name=WORKSPACE_WRITE_FILE,
            arguments={
                "workspace_id": str(workspace.workspace_id),
                "path": "new.txt",
                "content": "must remain denied",
            },
        )
        write_denied, = await allowed_toolset.dispatcher.dispatch(
            make_running_state(),
            (write_call,),
        )
        assert write_denied.error is not None
        assert write_denied.error.code == "permission_denied"
        assert (root / "new.txt").exists() is False

        runtime = allowed_toolset.create_agent_runtime(StubModelAdapter())
        assert isinstance(runtime, AgentRuntime)
        assert runtime._dispatcher is allowed_toolset.dispatcher
        assert runtime._runtime_store is runtime_store

        other_event_store = SQLiteEventStore(tmp_path / "other-runtime.db")
        try:
            other_runtime_store = SQLiteRuntimeStore(other_event_store)
            with pytest.raises(ValueError, match="同一个 runtime_store"):
                allowed_toolset.create_agent_runtime(
                    StubModelAdapter(),
                    runtime_store=other_runtime_store,
                )
        finally:
            other_event_store.close()
    finally:
        event_store.close()


@pytest.mark.asyncio
async def test_toolset_review_handler_persists_trusted_call_evidence(tmp_path) -> None:
    root = tmp_path / "git-project"
    root.mkdir()
    initialize_git_repository(root)
    (root / "README.md").write_text("reviewed by Forge\n", encoding="utf-8")

    workspace_registry = WorkspaceRegistry()
    workspace = workspace_registry.register(root, name="review-toolset-project")
    event_store = SQLiteEventStore(tmp_path / "review-runtime.db")
    runtime_store = SQLiteRuntimeStore(event_store)
    permission_engine = PermissionEngine(
        PermissionPolicy(
            rules=(
                PermissionRule(
                    tool_name=WORKSPACE_REVIEW_CHANGES,
                    action=PermissionAction.ALLOW,
                    reason="允许创建不可变审查证据",
                ),
            )
        )
    )
    toolset = WorkspaceToolset(
        workspace_registry,
        runtime_store,
        permission_engine=permission_engine,
    )
    try:
        state, call = make_executing_call(
            runtime_store,
            WORKSPACE_REVIEW_CHANGES,
            {"workspace_id": str(workspace.workspace_id)},
        )
        result, = await toolset.dispatcher.dispatch(state, (call,))

        assert result.error is None
        payload = json.loads(result.content)
        stored = runtime_store.get_workspace_change_review(uuid4())
        assert stored is None
        stored = runtime_store.get_workspace_change_review(
            __import__("uuid").UUID(payload["review_id"])
        )
        assert stored is not None
        assert stored.run_id == state.run_id
        assert stored.tool_call_id == call.id
        assert stored.workspace_id == workspace.workspace_id
        assert stored.snapshot_sha256 == payload["snapshot_sha256"]
    finally:
        event_store.close()
