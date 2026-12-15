"""Upgrade every supported starting schema and exercise DDL rollback."""

import sqlite3

import pytest

from forge.persistence import SQLiteEventStore, SQLiteRuntimeStore, runtime_store
from forge.persistence.migrations import MIGRATIONS


def schema(events):
    with events.transaction() as db:
        return tuple(
            tuple(row) for row in db.execute("SELECT name, sql FROM sqlite_master ORDER BY name")
        )


@pytest.mark.parametrize("version", range(1, len(MIGRATIONS) + 1))
def test_upgrade_preserves_existing_runs(version):
    class EarlierStore(SQLiteRuntimeStore):
        _SCHEMA_VERSION = version

    with SQLiteEventStore(":memory:") as events:
        EarlierStore(events)
        with events.transaction() as db:
            db.execute("INSERT INTO runtime_runs VALUES ('r','s',0,'queued','{}')")
        SQLiteRuntimeStore(events)
        first = schema(events)
        SQLiteRuntimeStore(events)
        assert schema(events) == first
        with events.transaction() as db:
            assert db.execute("SELECT run_id FROM runtime_runs").fetchone()[0] == "r"
            assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            assert db.execute("PRAGMA foreign_key_check").fetchall() == []
            assert db.execute("SELECT count(*) FROM runtime_store_schema_migrations").fetchone()[
                0
            ] == len(MIGRATIONS)


def test_failed_migration_rolls_back_all_new_versions(monkeypatch):
    with SQLiteEventStore(":memory:") as events:
        original = schema(events)
        broken = (*MIGRATIONS[:-1], (*MIGRATIONS[-1], "CREATE TABLE runtime_runs (id TEXT)"))
        with monkeypatch.context() as patch:
            patch.setattr(runtime_store, "MIGRATIONS", broken)
            with pytest.raises(sqlite3.OperationalError, match="already exists"):
                SQLiteRuntimeStore(events)
        assert schema(events) == original
        SQLiteRuntimeStore(events)
