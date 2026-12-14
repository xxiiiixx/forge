"""持久化多文件补丁事务、失败回滚与中断恢复测试。"""

import difflib
import hashlib
from datetime import UTC, datetime
from uuid import uuid4

import pytest

from forge.persistence import (
    SQLiteEventStore,
    SQLiteRuntimeStore,
    WorkspacePatchTransactionItem,
    WorkspacePatchTransactionRecord,
    WorkspacePatchTransactionStatus,
)
from forge.workspaces import (
    WorkspaceFileReader,
    WorkspacePatchApplier,
    WorkspacePatchConflictError,
    WorkspacePatchRecoveryError,
    WorkspacePatchSpec,
    WorkspaceRegistry,
)


def make_patch(path: str, before: str, after: str) -> str:
    """生成标准单文件 Unified Diff。"""
    return "".join(
        difflib.unified_diff(
            before.splitlines(keepends=True),
            after.splitlines(keepends=True),
            fromfile=f"a/{path}",
            tofile=f"b/{path}",
        )
    )


def make_environment(tmp_path, files: dict[str, str]):
    """创建共享 SQLiteRuntimeStore 的 owner-scoped 工作区。"""
    root = tmp_path / "project"
    root.mkdir()
    for relative_path, content in files.items():
        target = root / relative_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")

    event_store = SQLiteEventStore(tmp_path / "runtime.db")
    runtime_store = SQLiteRuntimeStore(event_store)
    registry = WorkspaceRegistry(runtime_store=runtime_store, owner_id="alice")
    workspace = registry.register(root, name="project")
    return root, event_store, runtime_store, registry, workspace


def make_specs(files: dict[str, tuple[str, str]]) -> tuple[WorkspacePatchSpec, ...]:
    """从路径和前后文本生成绑定原始 SHA-256 的补丁集合。"""
    return tuple(
        WorkspacePatchSpec(
            path=path,
            expected_sha256=hashlib.sha256(before.encode("utf-8")).hexdigest(),
            patch=make_patch(path, before, after),
        )
        for path, (before, after) in files.items()
    )


def create_pending_transaction(
    runtime_store: SQLiteRuntimeStore,
    workspace_id,
    files: dict[str, tuple[bytes, bytes]],
):
    """直接写入 prepared 日志，用于模拟进程在逐文件发布期间中断。"""
    transaction_id = uuid4()
    items = tuple(
        WorkspacePatchTransactionItem(
            transaction_id=transaction_id,
            ordinal=ordinal,
            path=path,
            original_sha256=hashlib.sha256(original).hexdigest(),
            new_sha256=hashlib.sha256(updated).hexdigest(),
            original_content=original,
            new_content=updated,
            additions=1,
            deletions=1,
            hunks=1,
        )
        for ordinal, (path, (original, updated)) in enumerate(files.items())
    )
    manifest_sha256 = WorkspacePatchApplier._manifest_sha256(
        transaction_id,
        workspace_id,
        items,
    )
    record = WorkspacePatchTransactionRecord(
        transaction_id=transaction_id,
        owner_id="alice",
        workspace_id=workspace_id,
        status=WorkspacePatchTransactionStatus.PREPARED,
        item_count=len(items),
        total_bytes=sum(
            len(item.original_content) + len(item.new_content) for item in items
        ),
        manifest_sha256=manifest_sha256,
        created_at=datetime.now(UTC),
    )
    runtime_store.create_workspace_patch_transaction(record, items)
    return transaction_id


def test_multi_file_patch_commits_all_files_and_discards_recovery_blobs(tmp_path) -> None:
    root, event_store, runtime_store, registry, workspace = make_environment(
        tmp_path,
        {
            "src/main.py": "print('old')\n",
            "config/settings.py": "DEBUG = False\n",
        },
    )
    try:
        applier = WorkspacePatchApplier(registry)
        result = applier.apply_unified_diffs(
            workspace.workspace_id,
            make_specs(
                {
                    "src/main.py": ("print('old')\n", "print('new')\n"),
                    "config/settings.py": ("DEBUG = False\n", "DEBUG = True\n"),
                }
            ),
        )

        assert (root / "src/main.py").read_text(encoding="utf-8") == "print('new')\n"
        assert (root / "config/settings.py").read_text(encoding="utf-8") == "DEBUG = True\n"
        assert len(result.files) == 2
        assert result.total_bytes_written == len("print('new')\n") + len("DEBUG = True\n")
        record, items = runtime_store.get_workspace_patch_transaction(
            result.transaction_id
        )
        assert record.status == WorkspacePatchTransactionStatus.COMMITTED
        assert record.manifest_sha256 == result.manifest_sha256
        assert items == ()
    finally:
        event_store.close()


def test_multi_file_validation_failure_does_not_modify_any_file_or_create_journal(
    tmp_path,
) -> None:
    root, event_store, runtime_store, registry, workspace = make_environment(
        tmp_path,
        {
            "first.py": "first = 1\n",
            "second.py": "second = 2\n",
        },
    )
    try:
        specs = list(
            make_specs(
                {
                    "first.py": ("first = 1\n", "first = 10\n"),
                    "second.py": ("second = 2\n", "second = 20\n"),
                }
            )
        )
        specs[1] = WorkspacePatchSpec(
            path=specs[1].path,
            expected_sha256="0" * 64,
            patch=specs[1].patch,
        )

        with pytest.raises(WorkspacePatchConflictError):
            WorkspacePatchApplier(registry).apply_unified_diffs(
                workspace.workspace_id,
                tuple(specs),
            )

        assert (root / "first.py").read_text(encoding="utf-8") == "first = 1\n"
        assert (root / "second.py").read_text(encoding="utf-8") == "second = 2\n"
        with event_store.transaction() as connection:
            count = connection.execute(
                "SELECT COUNT(*) AS count FROM workspace_patch_transactions"
            ).fetchone()["count"]
        assert count == 0
    finally:
        event_store.close()


def test_multi_file_patch_rejects_duplicate_paths_before_persisting(tmp_path) -> None:
    root, event_store, runtime_store, registry, workspace = make_environment(
        tmp_path,
        {"main.py": "value = 1\n"},
    )
    try:
        spec = make_specs({"main.py": ("value = 1\n", "value = 2\n")})[0]
        with pytest.raises(ValueError, match="不能重复修改"):
            WorkspacePatchApplier(registry).apply_unified_diffs(
                workspace.workspace_id,
                (spec, spec),
            )
        with event_store.transaction() as connection:
            count = connection.execute(
                "SELECT COUNT(*) AS count FROM workspace_patch_transactions"
            ).fetchone()["count"]
        assert count == 0
    finally:
        event_store.close()


def test_workspace_access_rolls_forward_a_partially_published_transaction(tmp_path) -> None:
    root, event_store, runtime_store, registry, workspace = make_environment(
        tmp_path,
        {
            "first.py": "first = 1\n",
            "second.py": "second = 2\n",
        },
    )
    try:
        transaction_id = create_pending_transaction(
            runtime_store,
            workspace.workspace_id,
            {
                "first.py": (b"first = 1\n", b"first = 10\n"),
                "second.py": (b"second = 2\n", b"second = 20\n"),
            },
        )
        # 模拟进程已原子发布第一个文件，随后在发布第二个文件前崩溃。
        (root / "first.py").write_bytes(b"first = 10\n")

        reader = WorkspaceFileReader(registry)
        assert reader.read_text(workspace.workspace_id, "second.py") == "second = 20\n"
        assert (root / "first.py").read_bytes() == b"first = 10\n"
        assert (root / "second.py").read_bytes() == b"second = 20\n"

        record, items = runtime_store.get_workspace_patch_transaction(transaction_id)
        assert record.status == WorkspacePatchTransactionStatus.COMMITTED
        assert items == ()
    finally:
        event_store.close()


def test_external_file_change_blocks_recovery_and_workspace_access(tmp_path) -> None:
    root, event_store, runtime_store, registry, workspace = make_environment(
        tmp_path,
        {
            "first.py": "first = 1\n",
            "second.py": "second = 2\n",
        },
    )
    try:
        transaction_id = create_pending_transaction(
            runtime_store,
            workspace.workspace_id,
            {
                "first.py": (b"first = 1\n", b"first = 10\n"),
                "second.py": (b"second = 2\n", b"second = 20\n"),
            },
        )
        (root / "second.py").write_bytes(b"external = True\n")

        with pytest.raises(WorkspacePatchRecoveryError):
            WorkspaceFileReader(registry).read_text(
                workspace.workspace_id,
                "first.py",
            )
        with pytest.raises(WorkspacePatchRecoveryError):
            registry.unregister(workspace.workspace_id)

        record, items = runtime_store.get_workspace_patch_transaction(transaction_id)
        assert record.status == WorkspacePatchTransactionStatus.RECOVERY_REQUIRED
        assert record.error_code == "recovery_failed"
        assert len(items) == 2
        assert (root / "first.py").read_bytes() == b"first = 1\n"
        assert (root / "second.py").read_bytes() == b"external = True\n"
    finally:
        event_store.close()


def test_failed_file_publish_rolls_back_already_replaced_files(tmp_path, monkeypatch) -> None:
    root, event_store, runtime_store, registry, workspace = make_environment(
        tmp_path,
        {
            "first.py": "first = 1\n",
            "second.py": "second = 2\n",
        },
    )
    try:
        applier = WorkspacePatchApplier(registry)
        original_write = applier._writer._write_registered_file
        calls = 0

        def fail_second_write(workspace_value, parts, content, overwrite):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise OSError("simulated disk write failure")
            return original_write(workspace_value, parts, content, overwrite)

        monkeypatch.setattr(
            applier._writer,
            "_write_registered_file",
            fail_second_write,
        )
        with pytest.raises(OSError, match="simulated disk write failure"):
            applier.apply_unified_diffs(
                workspace.workspace_id,
                make_specs(
                    {
                        "first.py": ("first = 1\n", "first = 10\n"),
                        "second.py": ("second = 2\n", "second = 20\n"),
                    }
                ),
            )

        assert calls == 3
        assert (root / "first.py").read_text(encoding="utf-8") == "first = 1\n"
        assert (root / "second.py").read_text(encoding="utf-8") == "second = 2\n"
        with event_store.transaction() as connection:
            row = connection.execute(
                "SELECT status FROM workspace_patch_transactions"
            ).fetchone()
        assert row["status"] == WorkspacePatchTransactionStatus.ROLLED_BACK.value
    finally:
        event_store.close()


def test_failed_rollback_keeps_journal_and_next_access_recovers(tmp_path, monkeypatch) -> None:
    root, event_store, runtime_store, registry, workspace = make_environment(
        tmp_path,
        {
            "first.py": "first = 1\n",
            "second.py": "second = 2\n",
        },
    )
    try:
        applier = WorkspacePatchApplier(registry)
        original_write = applier._writer._write_registered_file
        calls = 0

        def fail_publish_and_rollback(workspace_value, parts, content, overwrite):
            nonlocal calls
            calls += 1
            if calls in {2, 3}:
                raise OSError("simulated persistent write failure")
            return original_write(workspace_value, parts, content, overwrite)

        monkeypatch.setattr(
            applier._writer,
            "_write_registered_file",
            fail_publish_and_rollback,
        )
        with pytest.raises(WorkspacePatchRecoveryError):
            applier.apply_unified_diffs(
                workspace.workspace_id,
                make_specs(
                    {
                        "first.py": ("first = 1\n", "first = 10\n"),
                        "second.py": ("second = 2\n", "second = 20\n"),
                    }
                ),
            )

        with event_store.transaction() as connection:
            row = connection.execute(
                "SELECT transaction_id, status FROM workspace_patch_transactions"
            ).fetchone()
        assert row["status"] == WorkspacePatchTransactionStatus.RECOVERY_REQUIRED.value

        # 恢复写入能力后，普通文件读取会先自动完成日志中的事务。
        monkeypatch.setattr(applier._writer, "_write_registered_file", original_write)
        reader = WorkspaceFileReader(registry)
        assert reader.read_text(workspace.workspace_id, "second.py") == "second = 20\n"
        assert (root / "first.py").read_text(encoding="utf-8") == "first = 10\n"

        record, items = runtime_store.get_workspace_patch_transaction(
            __import__("uuid").UUID(row["transaction_id"])
        )
        assert record.status == WorkspacePatchTransactionStatus.COMMITTED
        assert items == ()
    finally:
        event_store.close()
