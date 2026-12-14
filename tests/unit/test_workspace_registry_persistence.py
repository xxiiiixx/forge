"""SQLite 持久化工作区登记与安全主体隔离测试。"""

import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from forge.persistence import SQLiteEventStore, SQLiteRuntimeStore
from forge.workspaces import (
    WorkspaceConflictError,
    WorkspaceNotFoundError,
    WorkspaceRegistry,
    WorkspaceRootUnavailableError,
)


def make_persistent_registry(
    database: Path,
    owner_id: str,
) -> tuple[WorkspaceRegistry, SQLiteEventStore]:
    """创建绑定到一个可信主体的持久化工作区登记表。"""
    event_store = SQLiteEventStore(database)
    runtime_store = SQLiteRuntimeStore(event_store)
    return (
        WorkspaceRegistry(runtime_store=runtime_store, owner_id=owner_id),
        event_store,
    )


def test_workspace_registrations_restore_after_sqlite_restart_and_are_owner_scoped(
    tmp_path,
) -> None:
    database = tmp_path / "workspace-registry.db"
    root = tmp_path / "project"
    root.mkdir()
    (root / "README.md").write_text("persistent workspace\n", encoding="utf-8")

    registry, event_store = make_persistent_registry(database, "principal-alice")
    workspace = registry.register(root, name="Forge Project")
    assert registry.is_persistent is True
    assert registry.owner_id == "principal-alice"
    assert registry.resolve_path(workspace.workspace_id, "README.md") == root / "README.md"
    event_store.close()

    alice, alice_event_store = make_persistent_registry(database, "principal-alice")
    bob, bob_event_store = make_persistent_registry(database, "principal-bob")
    try:
        assert alice.list() == (workspace,)
        assert alice.get(workspace.workspace_id) == workspace
        assert alice.resolve_path(workspace.workspace_id, "README.md") == root / "README.md"
        assert bob.list() == ()
        with pytest.raises(WorkspaceNotFoundError):
            bob.get(workspace.workspace_id)
    finally:
        alice_event_store.close()
        bob_event_store.close()


def test_workspace_registration_uniqueness_is_scoped_to_owner_and_survives_instances(
    tmp_path,
) -> None:
    database = tmp_path / "workspace-uniqueness.db"
    first_root = tmp_path / "first"
    second_root = tmp_path / "second"
    first_root.mkdir()
    second_root.mkdir()

    alice_a, event_store_a = make_persistent_registry(database, "alice")
    alice_b, event_store_b = make_persistent_registry(database, "alice")
    bob, event_store_bob = make_persistent_registry(database, "bob")
    try:
        first = alice_a.register(first_root, name="Forge")
        with pytest.raises(WorkspaceConflictError):
            alice_b.register(second_root, name="forge")

        # 同一个本地目录可以被另一个已认证主体独立授权登记。
        second = bob.register(first_root, name="Forge")
        assert first.workspace_id != second.workspace_id
        assert alice_a.list() == (first,)
        assert alice_b.list() == (first,)
        assert bob.list() == (second,)
    finally:
        event_store_a.close()
        event_store_b.close()
        event_store_bob.close()


def test_unregister_is_persisted_and_revokes_other_registry_instances(tmp_path) -> None:
    database = tmp_path / "workspace-unregister.db"
    root = tmp_path / "project"
    root.mkdir()

    first, first_event_store = make_persistent_registry(database, "alice")
    workspace = first.register(root, name="Project")
    second, second_event_store = make_persistent_registry(database, "alice")
    try:
        assert second.get(workspace.workspace_id) == workspace
        assert first.unregister(workspace.workspace_id) == workspace

        # 另一个进程中的旧 Registry 不能继续通过 get/access 使用已注销登记。
        with pytest.raises(WorkspaceNotFoundError):
            second.get(workspace.workspace_id)
        with pytest.raises(WorkspaceNotFoundError):
            second.resolve_path(workspace.workspace_id, "README.md")

        records = SQLiteRuntimeStore(first_event_store).list_workspace_registrations(
            "alice",
            include_unregistered=True,
        )
        assert len(records) == 1
        assert records[0].workspace_id == workspace.workspace_id
        assert records[0].unregistered_at is not None
        with first_event_store.transaction() as connection:
            with pytest.raises(sqlite3.IntegrityError, match="identity is immutable"):
                connection.execute(
                    "UPDATE workspace_registrations SET name = ? WHERE workspace_id = ?",
                    ("tampered", str(workspace.workspace_id)),
                )
            with pytest.raises(sqlite3.IntegrityError, match="cannot be deleted"):
                connection.execute(
                    "DELETE FROM workspace_registrations WHERE workspace_id = ?",
                    (str(workspace.workspace_id),),
                )
    finally:
        first_event_store.close()
        second_event_store.close()

    restored, restored_event_store = make_persistent_registry(database, "alice")
    try:
        assert restored.list() == ()
        replacement = restored.register(root, name="Project")
        assert replacement.workspace_id != workspace.workspace_id
    finally:
        restored_event_store.close()


def test_stale_registry_can_reregister_after_another_instance_unregisters(
    tmp_path,
) -> None:
    database = tmp_path / "workspace-reregister.db"
    root = tmp_path / "project"
    root.mkdir()

    first, first_event_store = make_persistent_registry(database, "alice")
    second, second_event_store = make_persistent_registry(database, "alice")
    try:
        original = first.register(root, name="Project")
        assert second.list() == (original,)

        first.unregister(original.workspace_id)
        assert second.list() == ()

        replacement = second.register(root, name="Project")
        assert replacement.workspace_id != original.workspace_id
        assert second.list() == (replacement,)
    finally:
        first_event_store.close()
        second_event_store.close()


def test_workspace_unregistration_rejects_timestamp_before_registration(
    tmp_path,
) -> None:
    event_store = SQLiteEventStore(tmp_path / "workspace-unregister-time.db")
    runtime_store = SQLiteRuntimeStore(event_store)
    registry = WorkspaceRegistry(
        runtime_store=runtime_store,
        owner_id="alice",
    )
    root = tmp_path / "project"
    root.mkdir()
    try:
        workspace = registry.register(root, name="Project")
        with pytest.raises(ValueError, match="不能早于登记时间"):
            runtime_store.unregister_workspace_registration(
                "alice",
                workspace.workspace_id,
                at=workspace.registered_at - timedelta(seconds=1),
            )
        assert registry.get(workspace.workspace_id) == workspace
    finally:
        event_store.close()


def test_persistent_registry_preserves_original_path_to_detect_symlink_replacement(
    tmp_path,
) -> None:
    database = tmp_path / "workspace-root-replacement.db"
    root = tmp_path / "project"
    outside = tmp_path / "outside"
    root.mkdir()
    outside.mkdir()

    registry, event_store = make_persistent_registry(database, "alice")
    workspace = registry.register(root, name="Project")
    event_store.close()

    root.rename(tmp_path / "original-project")
    try:
        root.symlink_to(outside, target_is_directory=True)
    except (NotImplementedError, OSError) as error:
        pytest.skip(f"当前环境不支持目录符号链接：{error}")

    restored, restored_event_store = make_persistent_registry(database, "alice")
    try:
        restored_workspace = restored.get(workspace.workspace_id)
        assert restored_workspace.root_path == root
        with pytest.raises(WorkspaceRootUnavailableError):
            restored.resolve_path(workspace.workspace_id, "secret.txt")
    finally:
        restored_event_store.close()


@pytest.mark.parametrize(
    "runtime_store,owner_id",
    [
        (None, "alice"),
        (object(), None),
    ],
)
def test_persistent_registry_requires_store_and_trusted_owner_together(
    runtime_store,
    owner_id,
) -> None:
    with pytest.raises((TypeError, ValueError)):
        WorkspaceRegistry(runtime_store=runtime_store, owner_id=owner_id)


def test_persistent_registry_rejects_blank_or_untrimmed_owner(tmp_path) -> None:
    event_store = SQLiteEventStore(tmp_path / "workspace-owner-validation.db")
    runtime_store = SQLiteRuntimeStore(event_store)
    try:
        with pytest.raises(ValueError):
            WorkspaceRegistry(runtime_store=runtime_store, owner_id=" ")
        with pytest.raises(ValueError):
            WorkspaceRegistry(runtime_store=runtime_store, owner_id=" alice ")
    finally:
        event_store.close()
