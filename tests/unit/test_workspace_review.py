"""工作区变更审查快照、风险标记与 ToolDispatcher 集成测试。"""

import hashlib
import json
import os
import shutil
import subprocess
from datetime import UTC, datetime
from uuid import uuid4

import pytest

from forge.models import RunBudget, RunState, RunStatus, ToolCall
from forge.runtime import StopController
from forge.tools import ToolDispatcher, ToolRegistry
from forge.workspaces import (
    WORKSPACE_REVIEW_CHANGES,
    WORKSPACE_REVIEW_CHANGES_DEFINITION,
    WORKSPACE_VERIFY_CHANGES,
    WORKSPACE_VERIFY_CHANGES_DEFINITION,
    WorkspaceChangeReviewer,
    WorkspaceChangeReviewLimitError,
    WorkspaceGitInspector,
    WorkspaceRegistry,
    create_workspace_review_handlers,
)

NOW = datetime(2026, 12, 15, 12, 0, tzinfo=UTC)
GIT = shutil.which("git")


@pytest.fixture
def review_workspace(tmp_path):
    """创建包含基线提交的临时仓库和已登记工作区。"""
    if GIT is None:
        pytest.skip("测试环境未安装 Git")
    root = tmp_path / "project"
    root.mkdir()

    def git(*arguments: str, check: bool = True) -> subprocess.CompletedProcess:
        """使用参数数组构造测试仓库，不经 Shell。"""
        return subprocess.run(
            [GIT, "-C", str(root), *arguments],
            check=check,
            capture_output=True,
            env={
                **os.environ,
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_CONFIG_GLOBAL": os.devnull,
                "GIT_TERMINAL_PROMPT": "0",
            },
        )

    git("init", "--quiet")
    git("config", "user.name", "Forge Review Test")
    git("config", "user.email", "review@example.invalid")
    (root / "README.md").write_text("initial\n", encoding="utf-8")
    (root / "delete-me.txt").write_text("delete me\n", encoding="utf-8")
    (root / "replace-me.txt").write_text("original content\n", encoding="utf-8")
    git("add", "README.md", "delete-me.txt", "replace-me.txt")
    git("commit", "--quiet", "-m", "initial commit")

    registry = WorkspaceRegistry()
    workspace = registry.register(root, name="review-test")
    inspector = WorkspaceGitInspector(registry)
    return root, registry, workspace, inspector, git


def make_reviewer(registry: WorkspaceRegistry, inspector: WorkspaceGitInspector, **kwargs):
    """使用固定时钟创建可重复验证的审查器。"""
    return WorkspaceChangeReviewer(
        registry,
        inspector,
        clock=lambda: NOW,
        **kwargs,
    )


def make_running_state() -> RunState:
    """创建允许调度只读审查工具的运行状态。"""
    return RunState(
        session_id=uuid4(),
        status=RunStatus.RUNNING,
        budget=RunBudget(
            max_model_steps=5,
            max_runtime_seconds=60,
            max_tool_calls=8,
            max_concurrent_tools=2,
            max_tool_output_bytes=16_384,
        ),
        created_at=NOW,
        updated_at=NOW,
        started_at=NOW,
    )


def make_dispatcher(reviewer: WorkspaceChangeReviewer, *, allow: bool = True) -> ToolDispatcher:
    """将审查与验证工具注册到真实 ToolDispatcher。"""
    registry = ToolRegistry(
        (
            WORKSPACE_REVIEW_CHANGES_DEFINITION,
            WORKSPACE_VERIFY_CHANGES_DEFINITION,
        )
    )
    return ToolDispatcher(
        registry,
        create_workspace_review_handlers(reviewer),
        authorizer=lambda state, tool, call: allow,
        stop_controller=StopController(clock=lambda: NOW),
    )


def test_git_status_exposes_blob_ids_modes_and_sensitive_metadata(review_workspace) -> None:
    root, registry, workspace, inspector, git = review_workspace
    (root / "README.md").write_text("staged version\n", encoding="utf-8")
    git("add", "README.md")
    (root / "README.md").write_text("worktree version\n", encoding="utf-8")
    (root / ".env").write_text("TOKEN=never-return-this\n", encoding="utf-8")

    default_status = inspector.status(workspace.workspace_id)
    review_status = inspector.status(
        workspace.workspace_id,
        include_sensitive_metadata=True,
    )

    assert ".env" not in {item.path for item in default_status.changes}
    assert ".env" in {item.path for item in review_status.changes}
    readme = next(item for item in review_status.changes if item.path == "README.md")
    assert readme.head_blob_oid is not None
    assert readme.index_blob_oid is not None
    assert readme.head_blob_oid != readme.index_blob_oid
    assert readme.head_mode == "100644"
    assert readme.index_mode == "100644"
    assert readme.worktree_mode == "100644"


def test_git_diff_stats_separate_staged_unstaged_and_handle_odd_paths(review_workspace) -> None:
    root, registry, workspace, inspector, git = review_workspace
    (root / "README.md").write_text("initial\nstaged\n", encoding="utf-8")
    git("add", "README.md")
    (root / "README.md").write_text("initial\nstaged\nunstaged\n", encoding="utf-8")

    odd_name = "line\tbreak\nname.txt"
    (root / odd_name).write_text("before\n", encoding="utf-8")
    git("add", odd_name)
    (root / odd_name).write_text("before\nafter\n", encoding="utf-8")

    staged = {item.path: item for item in inspector.diff_stats(workspace.workspace_id, staged=True)}
    unstaged = {item.path: item for item in inspector.diff_stats(workspace.workspace_id)}

    assert staged["README.md"].additions == 1
    assert staged["README.md"].deletions == 0
    assert unstaged["README.md"].additions == 1
    assert unstaged["README.md"].deletions == 0
    assert staged[odd_name].additions == 1
    assert unstaged[odd_name].additions == 1


def test_review_summarizes_file_kinds_hashes_stats_and_risks(review_workspace) -> None:
    root, registry, workspace, inspector, git = review_workspace
    (root / "README.md").write_text("initial\nstaged\n", encoding="utf-8")
    git("add", "README.md")
    (root / "README.md").write_text("initial\nstaged\nunstaged\n", encoding="utf-8")

    (root / "new-staged.txt").write_text("first\nsecond\n", encoding="utf-8")
    git("add", "new-staged.txt")
    untracked_directory = root / "untracked-dir"
    untracked_directory.mkdir()
    (untracked_directory / "nested.txt").write_text("new file\n", encoding="utf-8")
    (root / "delete-me.txt").unlink()

    workflow = root / ".github" / "workflows"
    workflow.mkdir(parents=True)
    (workflow / "pipeline.yml").write_text("name: test\n", encoding="utf-8")
    git("add", ".github/workflows/pipeline.yml")

    (root / "pyproject.toml").write_text("[project]\nname = 'example'\n", encoding="utf-8")
    git("add", "pyproject.toml")

    secret = "TOP_SECRET_SHOULD_NOT_APPEAR"
    (root / ".env").write_text(f"TOKEN={secret}\n", encoding="utf-8")

    result = make_reviewer(registry, inspector).review(workspace.workspace_id)
    by_path = {item.path: item for item in result.files}

    readme = by_path["README.md"]
    assert readme.change_type == "modified"
    assert readme.staged is True
    assert readme.unstaged is True
    assert readme.staged_additions == 1
    assert readme.unstaged_additions == 1
    assert readme.worktree_sha256 == hashlib.sha256(
        b"initial\nstaged\nunstaged\n"
    ).hexdigest()
    assert readme.head_blob_oid is not None
    assert readme.index_blob_oid is not None

    assert by_path["new-staged.txt"].change_type == "added"
    assert by_path["new-staged.txt"].head_blob_oid is None
    assert by_path["new-staged.txt"].index_blob_oid is not None
    assert by_path["untracked-dir/nested.txt"].change_type == "untracked"
    assert by_path["untracked-dir/nested.txt"].hash_state == "hashed"

    deleted = by_path["delete-me.txt"]
    assert deleted.change_type == "deleted"
    assert deleted.hash_state == "deleted"
    assert "deleted_file" in deleted.risk_flags

    pipeline = by_path[".github/workflows/pipeline.yml"]
    assert "automation_config" in pipeline.risk_flags
    assert "dependency_manifest" in by_path["pyproject.toml"].risk_flags

    sensitive = by_path[".env"]
    assert sensitive.sensitive is True
    assert sensitive.hash_state == "skipped_sensitive"
    assert sensitive.worktree_sha256 is None
    assert sensitive.head_blob_oid is None
    assert sensitive.index_blob_oid is None
    assert "sensitive_path" in sensitive.risk_flags
    assert secret not in result.model_dump_json()

    assert result.files_changed == len(result.files)
    assert result.staged_files >= 3
    assert result.unstaged_files >= 3
    assert result.untracked_files == 2
    assert result.sensitive_files == 1
    assert result.verification_ready is False
    assert "sensitive_file_contents_not_read" in result.warnings


def test_review_snapshot_is_stable_and_verification_detects_changes(review_workspace) -> None:
    root, registry, workspace, inspector, git = review_workspace
    (root / "README.md").write_text("stable review target\n", encoding="utf-8")
    reviewer = make_reviewer(registry, inspector)

    first = reviewer.review(workspace.workspace_id)
    second = reviewer.review(workspace.workspace_id)

    assert first.verification_ready is True
    assert first.snapshot_sha256 == second.snapshot_sha256
    assert first.reviewed_at == second.reviewed_at

    verified = reviewer.verify(
        workspace.workspace_id,
        first.snapshot_sha256,
        original_verification_ready=first.verification_ready,
    )
    assert verified.verifiable is True
    assert verified.matches is True
    assert verified.reason is None

    (root / "README.md").write_text("changed after review\n", encoding="utf-8")
    stale = reviewer.verify(
        workspace.workspace_id,
        first.snapshot_sha256,
        original_verification_ready=first.verification_ready,
    )
    assert stale.verifiable is True
    assert stale.matches is False
    assert stale.reason == "workspace_changed"


def test_review_verification_fails_closed_for_incomplete_evidence(review_workspace) -> None:
    root, registry, workspace, inspector, git = review_workspace
    (root / ".env").write_text("TOKEN=do-not-hash\n", encoding="utf-8")
    reviewer = make_reviewer(registry, inspector)
    review = reviewer.review(workspace.workspace_id)

    assert review.verification_ready is False
    original_incomplete = reviewer.verify(
        workspace.workspace_id,
        review.snapshot_sha256,
        original_verification_ready=False,
    )
    assert original_incomplete.verifiable is False
    assert original_incomplete.matches is None
    assert original_incomplete.reason == "original_review_not_verifiable"

    current_incomplete = reviewer.verify(
        workspace.workspace_id,
        "0" * 64,
        original_verification_ready=True,
    )
    assert current_incomplete.verifiable is False
    assert current_incomplete.matches is None
    assert current_incomplete.reason == "current_review_not_verifiable"


def test_review_coalesces_staged_delete_and_untracked_recreation(review_workspace) -> None:
    root, registry, workspace, inspector, git = review_workspace
    (root / "replace-me.txt").unlink()
    git("add", "-u", "replace-me.txt")
    (root / "replace-me.txt").write_text("replacement content\n", encoding="utf-8")

    result = make_reviewer(registry, inspector).review(workspace.workspace_id)

    replacements = [item for item in result.files if item.path == "replace-me.txt"]
    assert len(replacements) == 1
    replacement = replacements[0]
    assert replacement.change_type == "replaced"
    assert replacement.staged is True
    assert replacement.unstaged is True
    assert replacement.hash_state == "hashed"
    assert replacement.head_blob_oid is not None
    assert replacement.index_blob_oid is None
    assert "deleted_file" in replacement.risk_flags
    assert "untracked_file" in replacement.risk_flags
    assert result.untracked_files == 1
    assert result.verification_ready is True


def test_review_marks_merge_conflicts_unverifiable(review_workspace) -> None:
    root, registry, workspace, inspector, git = review_workspace
    (root / "conflict.txt").write_text("base\n", encoding="utf-8")
    git("add", "conflict.txt")
    git("commit", "--quiet", "-m", "add conflict fixture")
    git("branch", "feature")
    (root / "conflict.txt").write_text("main version\n", encoding="utf-8")
    git("commit", "--quiet", "-am", "main edit")
    git("checkout", "--quiet", "feature")
    (root / "conflict.txt").write_text("feature version\n", encoding="utf-8")
    git("commit", "--quiet", "-am", "feature edit")
    git("checkout", "--quiet", "-")
    merge = git("merge", "feature", check=False)
    assert merge.returncode != 0

    result = make_reviewer(registry, inspector).review(workspace.workspace_id)

    conflict = next(item for item in result.files if item.path == "conflict.txt")
    assert conflict.conflicted is True
    assert "merge_conflict" in conflict.risk_flags
    assert result.verification_ready is False
    assert "merge_conflicts_require_manual_review" in result.warnings


def test_review_marks_submodule_repositories_unverifiable(review_workspace) -> None:
    root, registry, workspace, inspector, git = review_workspace
    submodule_config = (
        '[submodule "external"]\n'
        "\tpath = external\n"
        "\turl = https://example.invalid/repo.git\n"
    )
    (root / ".gitmodules").write_text(submodule_config, encoding="utf-8")
    git("add", ".gitmodules")

    result = make_reviewer(registry, inspector).review(workspace.workspace_id)

    assert result.verification_ready is False
    assert "submodules_not_reviewed" in result.warnings


def test_review_marks_oversized_files_unverifiable(review_workspace) -> None:
    root, registry, workspace, inspector, git = review_workspace
    (root / "README.md").write_text("this file is larger than eight bytes\n", encoding="utf-8")
    reviewer = make_reviewer(registry, inspector, max_file_hash_bytes=8)

    result = reviewer.review(workspace.workspace_id)

    readme = next(item for item in result.files if item.path == "README.md")
    assert readme.hash_state == "too_large"
    assert "file_too_large_to_hash" in readme.risk_flags
    assert result.verification_ready is False
    assert "some_files_exceed_hash_limit" in result.warnings


def test_review_rejects_too_many_files(review_workspace) -> None:
    root, registry, workspace, inspector, git = review_workspace
    (root / "one.txt").write_text("one\n", encoding="utf-8")
    (root / "two.txt").write_text("two\n", encoding="utf-8")
    reviewer = make_reviewer(registry, inspector, max_review_files=1)

    with pytest.raises(WorkspaceChangeReviewLimitError):
        reviewer.review(workspace.workspace_id)


def test_review_rejects_mismatched_registry_and_invalid_limits(review_workspace) -> None:
    root, registry, workspace, inspector, git = review_workspace
    other_registry = WorkspaceRegistry()
    with pytest.raises(ValueError):
        WorkspaceChangeReviewer(other_registry, inspector)
    with pytest.raises(ValueError):
        WorkspaceChangeReviewer(registry, inspector, max_review_files=0)
    with pytest.raises(ValueError):
        WorkspaceChangeReviewer(registry, inspector, max_file_hash_bytes=0)


@pytest.mark.asyncio
async def test_review_tools_are_read_only_replay_safe_and_verifiable(review_workspace) -> None:
    root, registry, workspace, inspector, git = review_workspace
    (root / "README.md").write_text("reviewed by tool\n", encoding="utf-8")
    reviewer = make_reviewer(registry, inspector)
    dispatcher = make_dispatcher(reviewer)
    review_call = ToolCall(
        name=WORKSPACE_REVIEW_CHANGES,
        arguments={"workspace_id": str(workspace.workspace_id)},
    )

    review_result, = await dispatcher.dispatch(make_running_state(), (review_call,))

    assert review_result.error is None
    review_data = json.loads(review_result.content)
    assert review_data["verification_ready"] is True
    assert review_data["files"][0]["path"] == "README.md"

    verify_call = ToolCall(
        name=WORKSPACE_VERIFY_CHANGES,
        arguments={
            "review_id": review_data["review_id"],
            "workspace_id": str(workspace.workspace_id),
            "snapshot_sha256": review_data["snapshot_sha256"],
            "verification_ready": review_data["verification_ready"],
        },
    )
    verify_result, = await dispatcher.dispatch(make_running_state(), (verify_call,))
    assert verify_result.error is None
    assert json.loads(verify_result.content)["matches"] is True

    for name in (WORKSPACE_REVIEW_CHANGES, WORKSPACE_VERIFY_CHANGES):
        definition = dispatcher.registry.get(name)
        assert definition.read_only is True
        assert definition.replay_safe is True
        assert name in {schema["name"] for schema in dispatcher.registry.schemas()}


@pytest.mark.asyncio
async def test_review_tools_obey_dispatcher_authorization(review_workspace) -> None:
    _root, registry, workspace, inspector, _git = review_workspace
    dispatcher = make_dispatcher(make_reviewer(registry, inspector), allow=False)
    call = ToolCall(
        name=WORKSPACE_REVIEW_CHANGES,
        arguments={"workspace_id": str(workspace.workspace_id)},
    )

    result, = await dispatcher.dispatch(make_running_state(), (call,))

    assert result.error is not None
    assert result.error.code == "permission_denied"


@pytest.mark.asyncio
async def test_review_tool_handlers_validate_arguments(review_workspace) -> None:
    _root, registry, workspace, inspector, _git = review_workspace
    dispatcher = make_dispatcher(make_reviewer(registry, inspector))
    invalid_id = ToolCall(
        name=WORKSPACE_REVIEW_CHANGES,
        arguments={"workspace_id": "not-a-uuid"},
    )
    invalid_digest = ToolCall(
        name=WORKSPACE_VERIFY_CHANGES,
        arguments={
            "review_id": str(uuid4()),
            "workspace_id": str(workspace.workspace_id),
            "snapshot_sha256": "invalid",
            "verification_ready": True,
        },
    )
    invalid_ready = ToolCall(
        name=WORKSPACE_VERIFY_CHANGES,
        arguments={
            "review_id": str(uuid4()),
            "workspace_id": str(workspace.workspace_id),
            "snapshot_sha256": "0" * 64,
            "verification_ready": "yes",
        },
    )

    results = await dispatcher.dispatch(
        make_running_state(),
        (invalid_id, invalid_digest, invalid_ready),
    )

    assert all(result.error is not None for result in results)
    assert all(result.error.code == "invalid_tool_arguments" for result in results)
