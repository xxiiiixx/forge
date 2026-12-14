"""安全工作区补丁应用器与 ToolDispatcher 的集成测试。"""

import difflib
import hashlib
import json
from datetime import UTC, datetime
from uuid import uuid4

import pytest

from forge.models import RunBudget, RunState, RunStatus, ToolCall
from forge.runtime import StopController
from forge.tools import ToolDispatcher, ToolRegistry
from forge.workspaces import (
    WORKSPACE_APPLY_PATCH,
    WORKSPACE_APPLY_PATCH_DEFINITION,
    WORKSPACE_READ_FILE,
    WORKSPACE_READ_FILE_DEFINITION,
    WorkspaceFileReader,
    WorkspacePatchApplier,
    WorkspacePatchConflictError,
    WorkspacePatchError,
    WorkspacePathError,
    WorkspaceRegistry,
    create_workspace_patch_handlers,
    create_workspace_read_handlers,
)

NOW = datetime(2026, 12, 14, 12, 0, tzinfo=UTC)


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
            max_tool_output_bytes=16_384,
        ),
        created_at=NOW,
        updated_at=NOW,
        started_at=NOW,
    )


def make_patch(path: str, before: str, after: str) -> str:
    """生成标准单文件 Unified Diff，测试中不依赖外部 patch 命令。"""
    return "".join(
        difflib.unified_diff(
            before.splitlines(keepends=True),
            after.splitlines(keepends=True),
            fromfile=f"a/{path}",
            tofile=f"b/{path}",
        )
    )


def make_dispatcher(registry: WorkspaceRegistry, *, allow: bool = True) -> ToolDispatcher:
    """同时注册文件读取与补丁工具，并通过真实调度器执行。"""
    definitions = ToolRegistry(
        (WORKSPACE_READ_FILE_DEFINITION, WORKSPACE_APPLY_PATCH_DEFINITION)
    )
    handlers = {
        **create_workspace_read_handlers(WorkspaceFileReader(registry)),
        **create_workspace_patch_handlers(WorkspacePatchApplier(registry)),
    }
    return ToolDispatcher(
        definitions,
        handlers,
        authorizer=lambda state, tool, call: allow,
        stop_controller=StopController(clock=lambda: NOW),
    )


@pytest.mark.asyncio
async def test_workspace_apply_patch_uses_read_metadata_and_dispatcher(tmp_path) -> None:
    root = tmp_path / "project"
    source = root / "src" / "main.py"
    source.parent.mkdir(parents=True)
    original = "def greet():\n    return 'old'\n"
    updated = "def greet():\n    return 'new'\n\nprint(greet())\n"
    source.write_text(original, encoding="utf-8")
    workspace_registry = WorkspaceRegistry()
    workspace = workspace_registry.register(root, name="patch-target")
    dispatcher = make_dispatcher(workspace_registry)

    metadata_call = ToolCall(
        name=WORKSPACE_READ_FILE,
        arguments={
            "workspace_id": str(workspace.workspace_id),
            "path": "src/main.py",
            "include_metadata": True,
        },
    )
    metadata_result, = await dispatcher.dispatch(make_running_state(), (metadata_call,))
    assert metadata_result.error is None
    metadata = json.loads(metadata_result.content)
    assert metadata["content"] == original
    assert metadata["bytes_read"] == len(original.encode("utf-8"))
    assert metadata["sha256"] == hashlib.sha256(original.encode("utf-8")).hexdigest()

    patch_call = ToolCall(
        name=WORKSPACE_APPLY_PATCH,
        arguments={
            "workspace_id": str(workspace.workspace_id),
            "path": "src/main.py",
            "expected_sha256": metadata["sha256"],
            "patch": make_patch("src/main.py", original, updated),
        },
    )
    patch_result, = await dispatcher.dispatch(make_running_state(), (patch_call,))

    assert patch_result.error is None
    summary = json.loads(patch_result.content)
    assert summary["path"] == "src/main.py"
    assert summary["original_sha256"] == metadata["sha256"]
    assert summary["new_sha256"] == hashlib.sha256(updated.encode("utf-8")).hexdigest()
    assert summary["bytes_written"] == len(updated.encode("utf-8"))
    assert summary["additions"] == 3
    assert summary["deletions"] == 1
    assert summary["hunks"] == 1
    assert source.read_text(encoding="utf-8") == updated

    definition = dispatcher.registry.get(WORKSPACE_APPLY_PATCH)
    assert definition.read_only is False
    assert definition.replay_safe is False
    assert WORKSPACE_APPLY_PATCH in {
        schema["name"] for schema in dispatcher.registry.schemas()
    }


@pytest.mark.asyncio
async def test_workspace_read_metadata_is_opt_in_and_default_remains_plain_text(tmp_path) -> None:
    root = tmp_path / "project"
    root.mkdir()
    (root / "README.md").write_text("# Forge\n", encoding="utf-8")
    workspace_registry = WorkspaceRegistry()
    workspace = workspace_registry.register(root)
    dispatcher = make_dispatcher(workspace_registry)

    plain_call = ToolCall(
        name=WORKSPACE_READ_FILE,
        arguments={"workspace_id": str(workspace.workspace_id), "path": "README.md"},
    )
    metadata_call = ToolCall(
        name=WORKSPACE_READ_FILE,
        arguments={
            "workspace_id": str(workspace.workspace_id),
            "path": "README.md",
            "include_metadata": True,
        },
    )
    plain_result, = await dispatcher.dispatch(make_running_state(), (plain_call,))
    metadata_result, = await dispatcher.dispatch(make_running_state(), (metadata_call,))

    assert plain_result.error is None
    assert plain_result.content == "# Forge\n"
    assert metadata_result.error is None
    assert json.loads(metadata_result.content)["content"] == plain_result.content


@pytest.mark.asyncio
async def test_workspace_apply_patch_obeys_dispatcher_authorization(tmp_path) -> None:
    root = tmp_path / "project"
    root.mkdir()
    target = root / "main.py"
    original = "print('before')\n"
    target.write_text(original, encoding="utf-8")
    workspace_registry = WorkspaceRegistry()
    workspace = workspace_registry.register(root)
    dispatcher = make_dispatcher(workspace_registry, allow=False)
    call = ToolCall(
        name=WORKSPACE_APPLY_PATCH,
        arguments={
            "workspace_id": str(workspace.workspace_id),
            "path": "main.py",
            "expected_sha256": hashlib.sha256(original.encode("utf-8")).hexdigest(),
            "patch": make_patch("main.py", original, "print('after')\n"),
        },
    )

    result, = await dispatcher.dispatch(make_running_state(), (call,))

    assert result.error is not None
    assert result.error.code == "permission_denied"
    assert target.read_text(encoding="utf-8") == original


def test_patch_applier_rejects_stale_file_hash_without_modification(tmp_path) -> None:
    root = tmp_path / "project"
    root.mkdir()
    target = root / "main.py"
    original = "print('current')\n"
    target.write_text(original, encoding="utf-8")
    workspace_registry = WorkspaceRegistry()
    workspace = workspace_registry.register(root)
    applier = WorkspacePatchApplier(workspace_registry)

    with pytest.raises(WorkspacePatchConflictError):
        applier.apply_unified_diff(
            workspace.workspace_id,
            "main.py",
            make_patch("main.py", "print('old')\n", "print('new')\n"),
            expected_sha256="0" * 64,
        )

    assert target.read_text(encoding="utf-8") == original


def test_patch_applier_rejects_context_mismatch_without_modification(tmp_path) -> None:
    root = tmp_path / "project"
    root.mkdir()
    target = root / "main.py"
    original = "print('current')\n"
    target.write_text(original, encoding="utf-8")
    workspace_registry = WorkspaceRegistry()
    workspace = workspace_registry.register(root)
    applier = WorkspacePatchApplier(workspace_registry)

    with pytest.raises(WorkspacePatchConflictError):
        applier.apply_unified_diff(
            workspace.workspace_id,
            "main.py",
            make_patch("main.py", "print('different')\n", "print('patched')\n"),
            expected_sha256=hashlib.sha256(original.encode("utf-8")).hexdigest(),
        )

    assert target.read_text(encoding="utf-8") == original


@pytest.mark.parametrize(
    ("path", "patch"),
    [
        (
            "main.py",
            "--- a/other.py\n+++ b/other.py\n@@ -1 +1 @@\n-old\n+new\n",
        ),
        (
            "main.py",
            "--- a/main.py\n+++ b/other.py\n@@ -1 +1 @@\n-old\n+new\n",
        ),
        (
            "../outside.py",
            "--- a/../outside.py\n+++ b/../outside.py\n@@ -1 +1 @@\n-old\n+new\n",
        ),
        (
            "main.py",
            "--- /dev/null\n+++ b/main.py\n@@ -0,0 +1 @@\n+new\n",
        ),
        (
            "main.py",
            "--- a/main.py\n+++ /dev/null\n@@ -1 +0,0 @@\n-old\n",
        ),
        (
            "main.py",
            "--- a/main.py\n+++ b/main.py\n@@ -1 +1 @@\n-old\n+new\n"
            "--- a/other.py\n+++ b/other.py\n@@ -1 +1 @@\n-old\n+new\n",
        ),
    ],
)
def test_patch_applier_rejects_unsafe_or_multi_file_patch(
    tmp_path,
    path: str,
    patch: str,
) -> None:
    root = tmp_path / "project"
    root.mkdir()
    target = root / "main.py"
    original = "old\n"
    target.write_text(original, encoding="utf-8")
    workspace_registry = WorkspaceRegistry()
    workspace = workspace_registry.register(root)
    applier = WorkspacePatchApplier(workspace_registry)

    with pytest.raises((WorkspacePatchError, WorkspacePathError)):
        applier.apply_unified_diff(
            workspace.workspace_id,
            path,
            patch,
            expected_sha256=hashlib.sha256(original.encode("utf-8")).hexdigest(),
        )

    assert target.read_text(encoding="utf-8") == original


def test_patch_applier_preserves_crlf_line_endings(tmp_path) -> None:
    root = tmp_path / "project"
    root.mkdir()
    target = root / "main.py"
    original = "first\r\nsecond\r\n"
    updated = "first\r\nchanged\r\n"
    target.write_bytes(original.encode("utf-8"))
    workspace_registry = WorkspaceRegistry()
    workspace = workspace_registry.register(root)
    applier = WorkspacePatchApplier(workspace_registry)

    result = applier.apply_unified_diff(
        workspace.workspace_id,
        "main.py",
        make_patch("main.py", original, updated),
        expected_sha256=hashlib.sha256(original.encode("utf-8")).hexdigest(),
    )

    assert result.new_sha256 == hashlib.sha256(updated.encode("utf-8")).hexdigest()
    assert target.read_bytes() == updated.encode("utf-8")


def test_patch_applier_rejects_sensitive_paths_before_reading(tmp_path) -> None:
    root = tmp_path / "project"
    root.mkdir()
    secret = root / ".env"
    original = "TOKEN=secret\n"
    secret.write_text(original, encoding="utf-8")
    workspace_registry = WorkspaceRegistry()
    workspace = workspace_registry.register(root)
    applier = WorkspacePatchApplier(workspace_registry)

    with pytest.raises(WorkspacePathError):
        applier.apply_unified_diff(
            workspace.workspace_id,
            ".env",
            make_patch(".env", original, "TOKEN=changed\n"),
            expected_sha256=hashlib.sha256(original.encode("utf-8")).hexdigest(),
        )

    assert secret.read_text(encoding="utf-8") == original


def test_patch_handler_factory_requires_secure_applier() -> None:
    with pytest.raises(TypeError):
        create_workspace_patch_handlers(object())  # type: ignore[arg-type]
