"""持久化工作区审查账本与可信工具上下文测试。"""

import json
import os
import shutil
import sqlite3
import subprocess
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from forge.events import RuntimeEventType, ToolCallStartedData
from forge.models import (
    Message,
    MessageRole,
    RunBudget,
    RunState,
    RunStatus,
    ToolCall,
)
from forge.persistence import (
    RuntimeEventDraft,
    SQLiteEventStore,
    SQLiteRuntimeStore,
    ToolInvocationDraft,
    WorkspaceChangeReviewConflictError,
)
from forge.runtime import StopController
from forge.tools import ToolDispatcher, ToolRegistry
from forge.workspaces import (
    WORKSPACE_REVIEW_CHANGES_DEFINITION,
    WORKSPACE_VERIFY_CHANGES_DEFINITION,
    WorkspaceChangeReviewer,
    WorkspaceGitInspector,
    WorkspaceRegistry,
    create_workspace_review_ledger_handlers,
)

NOW = datetime(2026, 12, 15, 12, 0, tzinfo=UTC)
GIT = shutil.which("git")


@pytest.fixture
def review_ledger_environment(tmp_path):
    """创建共享 SQLite 仓储和一个已登记的临时 Git 工作区。"""
    if GIT is None:
        pytest.skip("测试环境未安装 Git")

    database = tmp_path / "forge-review-ledger.db"
    event_store = SQLiteEventStore(database)
    runtime_store = SQLiteRuntimeStore(event_store)

    root = tmp_path / "project"
    root.mkdir()

    def git(*arguments: str) -> subprocess.CompletedProcess:
        """通过参数数组初始化测试仓库，不使用 Shell。"""
        return subprocess.run(
            [GIT, "-C", str(root), *arguments],
            check=True,
            capture_output=True,
            env={
                **os.environ,
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_CONFIG_GLOBAL": os.devnull,
                "GIT_TERMINAL_PROMPT": "0",
            },
        )

    git("init", "--quiet")
    git("config", "user.name", "Forge Review Ledger Test")
    git("config", "user.email", "ledger@example.invalid")
    (root / "README.md").write_text("initial\n", encoding="utf-8")
    git("add", "README.md")
    git("commit", "--quiet", "-m", "initial commit")

    workspace_registry = WorkspaceRegistry()
    workspace = workspace_registry.register(root, name="review-ledger-test")
    reviewer = WorkspaceChangeReviewer(
        workspace_registry,
        WorkspaceGitInspector(workspace_registry),
        clock=lambda: NOW + timedelta(seconds=10),
    )
    yield database, event_store, runtime_store, root, workspace, reviewer
    event_store.close()


def make_executing_call(
    runtime_store: SQLiteRuntimeStore,
    tool_name: str,
    arguments: dict,
):
    """建立已持久化并进入 executing 阶段的真实 Forge 工具调用。"""
    queued = RunState(
        session_id=uuid4(),
        budget=RunBudget(
            max_model_steps=5,
            max_runtime_seconds=60,
            max_tool_calls=10,
            max_concurrent_tools=2,
            max_tool_output_bytes=16_384,
        ),
        created_at=NOW,
        updated_at=NOW,
    )
    runtime_store.create_run(queued)
    running = queued.transition(RunStatus.RUNNING, at=NOW + timedelta(seconds=1))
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


def make_ledger_dispatcher(
    reviewer: WorkspaceChangeReviewer,
    runtime_store: SQLiteRuntimeStore,
) -> ToolDispatcher:
    """构建使用可信上下文和持久化账本的审查工具调度器。"""
    registry = ToolRegistry(
        (
            WORKSPACE_REVIEW_CHANGES_DEFINITION,
            WORKSPACE_VERIFY_CHANGES_DEFINITION,
        )
    )
    return ToolDispatcher(
        registry,
        {},
        contextual_handlers=create_workspace_review_ledger_handlers(
            reviewer,
            runtime_store,
        ),
        authorizer=lambda state, tool, call: True,
        stop_controller=StopController(clock=lambda: NOW + timedelta(seconds=5)),
    )


def test_review_tool_persists_snapshot_and_replay_cannot_overwrite(
    review_ledger_environment,
) -> None:
    database, event_store, store, root, workspace, reviewer = review_ledger_environment
    (root / "README.md").write_text("reviewed content\n", encoding="utf-8")
    dispatcher = make_ledger_dispatcher(reviewer, store)
    state, call = make_executing_call(
        store,
        "workspace.review_changes",
        {"workspace_id": str(workspace.workspace_id)},
    )

    first, = pytest.run(asyncio_dispatch(dispatcher, state, call))
    assert first.error is None
    review_data = json.loads(first.content)
    record = store.get_workspace_change_review(uuid4())
    assert record is None

    stored = store.get_workspace_change_review(
        __import__("uuid").UUID(review_data["review_id"])
    )
    assert stored is not None
    assert stored.run_id == state.run_id
    assert stored.tool_call_id == call.id
    assert stored.workspace_id == workspace.workspace_id
    assert stored.snapshot_sha256 == review_data["snapshot_sha256"]
    assert len(store.list_workspace_change_reviews(run_id=state.run_id)) == 1

    replayed, = pytest.run(asyncio_dispatch(dispatcher, state, call))
    assert replayed.error is None
    assert replayed.content == first.content
    assert len(store.list_workspace_change_reviews(run_id=state.run_id)) == 1

    (root / "README.md").write_text("changed after first review\n", encoding="utf-8")
    changed_replay, = pytest.run(asyncio_dispatch(dispatcher, state, call))
    assert changed_replay.error is not None
    assert changed_replay.error.code == "tool_execution_failed"
    assert store.get_workspace_change_review(stored.review_id) == stored

    with event_store.transaction() as connection:
        with pytest.raises(sqlite3.IntegrityError, match="immutable"):
            connection.execute(
                "UPDATE workspace_change_reviews SET snapshot_sha256 = ? WHERE review_id = ?",
                ("0" * 64, str(stored.review_id)),
            )
        with pytest.raises(sqlite3.IntegrityError, match="immutable"):
            connection.execute(
                "DELETE FROM workspace_change_reviews WHERE review_id = ?",
                (str(stored.review_id),),
            )


def test_verification_tool_persists_result_and_replay_is_idempotent(
    review_ledger_environment,
) -> None:
    _database, _event_store, store, root, workspace, reviewer = review_ledger_environment
    dispatcher = make_ledger_dispatcher(reviewer, store)
    review_state, review_call = make_executing_call(
        store,
        "workspace.review_changes",
        {"workspace_id": str(workspace.workspace_id)},
    )
    review_result, = pytest.run(asyncio_dispatch(dispatcher, review_state, review_call))
    assert review_result.error is None
    review_data = json.loads(review_result.content)

    (root / "README.md").write_text("changed after review\n", encoding="utf-8")
    verify_state, verify_call = make_executing_call(
        store,
        "workspace.verify_changes",
        {
            "review_id": review_data["review_id"],
            "workspace_id": str(workspace.workspace_id),
            "snapshot_sha256": review_data["snapshot_sha256"],
            "verification_ready": review_data["verification_ready"],
        },
    )
    first, = pytest.run(asyncio_dispatch(dispatcher, verify_state, verify_call))
    assert first.error is None
    verification_data = json.loads(first.content)
    assert verification_data["review_id"] == review_data["review_id"]
    assert verification_data["verifiable"] is True
    assert verification_data["matches"] is False
    assert verification_data["reason"] == "workspace_changed"

    verifications = store.list_workspace_change_review_verifications(
        __import__("uuid").UUID(review_data["review_id"])
    )
    assert len(verifications) == 1
    assert verifications[0].run_id == verify_state.run_id
    assert verifications[0].tool_call_id == verify_call.id

    replayed, = pytest.run(asyncio_dispatch(dispatcher, verify_state, verify_call))
    assert replayed.error is None
    assert replayed.content == first.content
    assert len(
        store.list_workspace_change_review_verifications(
            __import__("uuid").UUID(review_data["review_id"])
        )
    ) == 1

    (root / "README.md").write_text("changed again after verification\n", encoding="utf-8")
    changed_replay, = pytest.run(asyncio_dispatch(dispatcher, verify_state, verify_call))
    assert changed_replay.error is not None
    assert changed_replay.error.code == "tool_execution_failed"
    assert store.list_workspace_change_review_verifications(
        __import__("uuid").UUID(review_data["review_id"])
    )[0] == verifications[0]


def test_review_ledger_survives_sqlite_reopen(review_ledger_environment) -> None:
    database, event_store, store, root, workspace, reviewer = review_ledger_environment
    (root / "README.md").write_text("persist me\n", encoding="utf-8")
    dispatcher = make_ledger_dispatcher(reviewer, store)
    state, call = make_executing_call(
        store,
        "workspace.review_changes",
        {"workspace_id": str(workspace.workspace_id)},
    )

    result, = pytest.run(asyncio_dispatch(dispatcher, state, call))
    assert result.error is None
    review_id = __import__("uuid").UUID(json.loads(result.content)["review_id"])

    event_store.close()
    reopened_event_store = SQLiteEventStore(database)
    reopened_store = SQLiteRuntimeStore(reopened_event_store)
    try:
        stored = reopened_store.get_workspace_change_review(review_id)
        assert stored is not None
        assert stored.run_id == state.run_id
        assert stored.tool_call_id == call.id
        assert stored.snapshot_sha256 == json.loads(result.content)["snapshot_sha256"]
        assert len(
            reopened_store.list_workspace_change_reviews(
                workspace_id=workspace.workspace_id
            )
        ) == 1
    finally:
        reopened_event_store.close()


async def asyncio_dispatch(
    dispatcher: ToolDispatcher,
    state: RunState,
    call: ToolCall,
):
    """在测试协程中调度一次工具调用。"""
    return await dispatcher.dispatch(state, (call,))


