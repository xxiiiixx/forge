"""只读 Git 工作区检查器及 ToolDispatcher 集成测试。"""

import json
import os
import shutil
import subprocess
import sys
from datetime import UTC, datetime
from uuid import uuid4

import pytest

from forge.models import RunBudget, RunState, RunStatus, ToolCall
from forge.runtime import StopController
from forge.tools import ToolDispatcher, ToolRegistry
from forge.workspaces import (
    WORKSPACE_GIT_DIFF,
    WORKSPACE_GIT_DIFF_DEFINITION,
    WORKSPACE_GIT_LOG,
    WORKSPACE_GIT_LOG_DEFINITION,
    WORKSPACE_GIT_STATUS,
    WORKSPACE_GIT_STATUS_DEFINITION,
    WorkspaceGitInspector,
    WorkspaceGitMetadataError,
    WorkspaceGitNotRepositoryError,
    WorkspaceGitOutputTooLargeError,
    WorkspaceRegistry,
    create_workspace_git_handlers,
)

NOW = datetime(2026, 12, 14, 12, 0, tzinfo=UTC)
GIT = shutil.which("git")


def make_running_state() -> RunState:
    """创建可调度工具的运行状态。"""
    return RunState(
        session_id=uuid4(),
        status=RunStatus.RUNNING,
        budget=RunBudget(
            max_model_steps=5,
            max_runtime_seconds=60,
            max_tool_calls=8,
            max_concurrent_tools=2,
            max_tool_output_bytes=4096,
        ),
        created_at=NOW,
        updated_at=NOW,
        started_at=NOW,
    )


@pytest.fixture
def git_workspace(tmp_path):
    """创建有一次初始提交的临时 Git 工作区。"""
    if GIT is None:
        pytest.skip("测试环境未安装 Git")
    root = tmp_path / "project"
    root.mkdir()

    def git(*arguments: str, check: bool = True) -> subprocess.CompletedProcess:
        """使用固定 Git 可执行文件构造测试仓库，不经 Shell。"""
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
    git("config", "user.name", "Forge Test")
    git("config", "user.email", "forge@example.invalid")
    (root / "README.md").write_text("initial\n", encoding="utf-8")
    git("add", "README.md")
    git("commit", "--quiet", "-m", "initial commit")

    registry = WorkspaceRegistry()
    workspace = registry.register(root, name="git-test")
    return root, registry, workspace, git


def make_dispatcher(
    inspector: WorkspaceGitInspector,
    *,
    allow: bool = True,
) -> ToolDispatcher:
    """将三个 Git 只读工具注册到真实 ToolDispatcher。"""
    registry = ToolRegistry(
        (
            WORKSPACE_GIT_STATUS_DEFINITION,
            WORKSPACE_GIT_DIFF_DEFINITION,
            WORKSPACE_GIT_LOG_DEFINITION,
        )
    )
    return ToolDispatcher(
        registry,
        create_workspace_git_handlers(inspector),
        authorizer=lambda state, tool, call: allow,
        stop_controller=StopController(clock=lambda: NOW),
    )


def test_git_status_reports_branch_and_all_safe_change_kinds(git_workspace) -> None:
    root, registry, workspace, git = git_workspace
    (root / "README.md").write_text("working tree change\n", encoding="utf-8")
    (root / "staged.py").write_text("staged = True\n", encoding="utf-8")
    git("add", "staged.py")
    (root / "untracked.py").write_text("untracked = True\n", encoding="utf-8")
    (root / ".env").write_text("TOKEN=do-not-expose\n", encoding="utf-8")

    result = WorkspaceGitInspector(registry).status(workspace.workspace_id)

    assert result.branch
    assert result.head_sha is not None
    assert len(result.head_sha) == 40
    assert result.upstream is None
    assert result.ahead == 0
    assert result.behind == 0
    by_path = {change.path: change for change in result.changes}
    assert by_path["README.md"].index_status == "."
    assert by_path["README.md"].worktree_status == "M"
    assert by_path["staged.py"].index_status == "A"
    assert by_path["staged.py"].worktree_status == "."
    assert by_path["untracked.py"].untracked is True
    assert by_path["untracked.py"].index_status == "?"
    assert ".env" not in by_path
    assert result.sensitive_changes_omitted == 1


def test_git_status_identifies_merge_conflicts(git_workspace) -> None:
    root, registry, workspace, git = git_workspace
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

    result = WorkspaceGitInspector(registry).status(workspace.workspace_id)

    conflict = next(change for change in result.changes if change.path == "conflict.txt")
    assert conflict.conflicted is True
    assert "U" in (conflict.index_status + conflict.worktree_status)


def test_git_diff_separates_staged_and_unstaged_and_excludes_secrets(git_workspace) -> None:
    root, registry, workspace, git = git_workspace
    (root / "README.md").write_text("unstaged visible change\n", encoding="utf-8")
    (root / "staged.py").write_text("staged visible change\n", encoding="utf-8")
    (root / ".env").write_text("TOKEN=TOP_SECRET\n", encoding="utf-8")
    (root / "src").mkdir()
    (root / "src" / ".env").write_text("NESTED=TOP_SECRET\n", encoding="utf-8")
    (root / "private.pem").write_text("PRIVATE_KEY_MATERIAL\n", encoding="utf-8")
    (root / "node_modules").mkdir()
    (root / "node_modules" / "bundle.js").write_text("GENERATED_SECRET\n", encoding="utf-8")
    git("add", "staged.py", ".env", "src/.env", "private.pem", "node_modules/bundle.js")

    inspector = WorkspaceGitInspector(registry)
    unstaged = inspector.diff(workspace.workspace_id)
    staged = inspector.diff(workspace.workspace_id, staged=True)

    assert "README.md" in unstaged.diff
    assert "unstaged visible change" in unstaged.diff
    assert "staged.py" not in unstaged.diff
    assert "staged.py" in staged.diff
    assert "staged visible change" in staged.diff
    assert "TOP_SECRET" not in unstaged.diff + staged.diff
    assert "PRIVATE_KEY_MATERIAL" not in unstaged.diff + staged.diff
    assert "GENERATED_SECRET" not in unstaged.diff + staged.diff
    assert unstaged.staged is False
    assert staged.staged is True
    assert unstaged.bytes_read == len(unstaged.diff.encode("utf-8"))


def test_git_log_returns_bounded_commit_summaries(git_workspace) -> None:
    root, registry, workspace, git = git_workspace
    (root / "second.txt").write_text("second\n", encoding="utf-8")
    git("add", "second.txt")
    git("commit", "--quiet", "-m", "second commit")

    result = WorkspaceGitInspector(registry).log(workspace.workspace_id, limit=1)

    assert len(result.commits) == 1
    assert result.commits[0].sha
    assert result.commits[0].author == "Forge Test"
    assert result.commits[0].committed_at.startswith("20")
    assert result.commits[0].subject == "second commit"


def test_git_inspector_rejects_non_repository(tmp_path) -> None:
    root = tmp_path / "not-a-repo"
    root.mkdir()
    registry = WorkspaceRegistry()
    workspace = registry.register(root)

    with pytest.raises(WorkspaceGitNotRepositoryError):
        WorkspaceGitInspector(registry).status(workspace.workspace_id)


def test_git_inspector_rejects_linked_worktree_git_file(tmp_path) -> None:
    root = tmp_path / "worktree"
    root.mkdir()
    (root / ".git").write_text("gitdir: /outside/repository\n", encoding="utf-8")
    registry = WorkspaceRegistry()
    workspace = registry.register(root)

    with pytest.raises(WorkspaceGitMetadataError):
        WorkspaceGitInspector(registry).status(workspace.workspace_id)


def test_git_inspector_rejects_config_includes_and_object_alternates(git_workspace) -> None:
    root, registry, workspace, _git = git_workspace
    config = root / ".git" / "config"
    config.write_text(
        config.read_text(encoding="utf-8") + '\n[include]\n\tpath = /outside/secret-config\n',
        encoding="utf-8",
    )
    with pytest.raises(WorkspaceGitMetadataError):
        WorkspaceGitInspector(registry).status(workspace.workspace_id)

    config.write_text(
        '\n'.join(
            line for line in config.read_text(encoding="utf-8").splitlines()
            if not line.strip().startswith("[include]")
            and not line.strip().startswith("path = /outside/secret-config")
        ),
        encoding="utf-8",
    )
    alternates = root / ".git" / "objects" / "info" / "alternates"
    alternates.parent.mkdir(parents=True, exist_ok=True)
    alternates.write_text("/outside/objects\n", encoding="utf-8")
    with pytest.raises(WorkspaceGitMetadataError):
        WorkspaceGitInspector(registry).status(workspace.workspace_id)


def test_git_inspector_rejects_symlinks_inside_git_metadata(git_workspace, tmp_path) -> None:
    root, registry, workspace, _git = git_workspace
    outside = tmp_path / "outside-pack"
    outside.write_text("not a pack", encoding="utf-8")
    pack_directory = root / ".git" / "objects" / "pack"
    pack_directory.mkdir(parents=True, exist_ok=True)
    try:
        (pack_directory / "external.pack").symlink_to(outside)
    except OSError:
        pytest.skip("测试环境不支持创建符号链接")

    with pytest.raises(WorkspaceGitMetadataError):
        WorkspaceGitInspector(registry).status(workspace.workspace_id)


@pytest.mark.skipif(os.name == "nt", reason="外部可执行文件测试仅在 POSIX 环境运行")
def test_git_diff_never_runs_repository_configured_external_diff(
    git_workspace,
    tmp_path,
) -> None:
    root, registry, workspace, git = git_workspace
    marker = tmp_path / "external-diff-was-run"
    external_diff = tmp_path / "external_diff.py"
    external_diff.write_text(
        f"#!{sys.executable}\nfrom pathlib import Path\n"
        f"Path({str(marker)!r}).write_text('executed')\n",
        encoding="utf-8",
    )
    external_diff.chmod(0o700)
    git("config", "diff.external", str(external_diff))
    (root / "README.md").write_text("changed content\n", encoding="utf-8")

    result = WorkspaceGitInspector(registry).diff(workspace.workspace_id)

    assert "changed content" in result.diff
    assert not marker.exists()


def test_git_diff_enforces_output_limit(git_workspace) -> None:
    root, registry, workspace, _git = git_workspace
    (root / "README.md").write_text("x" * 2_000 + "\n", encoding="utf-8")
    inspector = WorkspaceGitInspector(registry, max_output_bytes=256)

    with pytest.raises(WorkspaceGitOutputTooLargeError):
        inspector.diff(workspace.workspace_id)


@pytest.mark.asyncio
async def test_git_tools_are_exposed_as_read_only_replay_safe_dispatcher_tools(
    git_workspace,
) -> None:
    root, registry, workspace, _git = git_workspace
    (root / "README.md").write_text("visible change\n", encoding="utf-8")
    dispatcher = make_dispatcher(WorkspaceGitInspector(registry))
    calls = (
        ToolCall(
            name=WORKSPACE_GIT_STATUS,
            arguments={"workspace_id": str(workspace.workspace_id)},
        ),
        ToolCall(
            name=WORKSPACE_GIT_DIFF,
            arguments={"workspace_id": str(workspace.workspace_id)},
        ),
        ToolCall(
            name=WORKSPACE_GIT_LOG,
            arguments={"workspace_id": str(workspace.workspace_id), "limit": 5},
        ),
    )

    results = await dispatcher.dispatch(make_running_state(), calls)

    assert all(result.error is None for result in results)
    assert json.loads(results[0].content)["branch"]
    assert "visible change" in json.loads(results[1].content)["diff"]
    assert json.loads(results[2].content)["commits"][0]["subject"] == "initial commit"
    for name in (WORKSPACE_GIT_STATUS, WORKSPACE_GIT_DIFF, WORKSPACE_GIT_LOG):
        definition = dispatcher.registry.get(name)
        assert definition.read_only is True
        assert definition.replay_safe is True
        assert name in {schema["name"] for schema in dispatcher.registry.schemas()}


@pytest.mark.asyncio
async def test_git_tools_obey_dispatcher_authorization(git_workspace) -> None:
    _root, registry, workspace, _git = git_workspace
    dispatcher = make_dispatcher(WorkspaceGitInspector(registry), allow=False)
    call = ToolCall(
        name=WORKSPACE_GIT_STATUS,
        arguments={"workspace_id": str(workspace.workspace_id)},
    )

    result, = await dispatcher.dispatch(make_running_state(), (call,))

    assert result.error is not None
    assert result.error.code == "permission_denied"


@pytest.mark.asyncio
async def test_git_tool_handlers_validate_workspace_and_options(git_workspace) -> None:
    _root, registry, workspace, _git = git_workspace
    dispatcher = make_dispatcher(WorkspaceGitInspector(registry))
    invalid_id = ToolCall(
        name=WORKSPACE_GIT_STATUS,
        arguments={"workspace_id": "not-a-uuid"},
    )
    invalid_staged = ToolCall(
        name=WORKSPACE_GIT_DIFF,
        arguments={"workspace_id": str(workspace.workspace_id), "staged": "yes"},
    )
    invalid_limit = ToolCall(
        name=WORKSPACE_GIT_LOG,
        arguments={"workspace_id": str(workspace.workspace_id), "limit": True},
    )

    results = await dispatcher.dispatch(
        make_running_state(),
        (invalid_id, invalid_staged, invalid_limit),
    )

    assert all(result.error is not None for result in results)
    assert results[0].error.code == "invalid_tool_arguments"
    assert results[1].error.code == "invalid_tool_arguments"
    assert results[2].error.code == "invalid_tool_arguments"


def test_git_handler_factory_requires_inspector() -> None:
    with pytest.raises(TypeError):
        create_workspace_git_handlers(object())  # type: ignore[arg-type]


def test_git_inspector_rejects_invalid_resource_limits(git_workspace) -> None:
    _, registry, _, _ = git_workspace
    with pytest.raises(ValueError):
        WorkspaceGitInspector(registry, timeout_seconds=0)
    with pytest.raises(ValueError):
        WorkspaceGitInspector(registry, max_output_bytes=255)
    with pytest.raises(ValueError):
        WorkspaceGitInspector(registry, max_metadata_entries=99)
