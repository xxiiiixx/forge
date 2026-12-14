"""FastAPI 应用入口和 WorkerLeaseReaper 生命周期测试。"""

import asyncio
from uuid import UUID

import pytest
from pydantic import ValidationError

from forge.api import ForgeApiSettings, create_app
from forge.persistence import EventStoreError, SQLiteEventStore, SQLiteRuntimeStore
from forge.runtime import WorkerLeaseReaper


@pytest.mark.asyncio
async def test_app_lifespan_starts_reaper_and_closes_database(tmp_path) -> None:
    database_path = tmp_path / "nested" / "forge-api.db"
    app = create_app(
        ForgeApiSettings(
            database_path=database_path,
            worker_reaper_interval_seconds=0.01,
            worker_reaper_batch_size=7,
        )
    )
    assert database_path.exists() is False
    assert database_path.parent.exists() is False

    async with app.router.lifespan_context(app):
        assert database_path.exists()
        assert database_path.parent.exists()
        assert isinstance(app.state.event_store, SQLiteEventStore)
        assert isinstance(app.state.runtime_store, SQLiteRuntimeStore)
        assert isinstance(app.state.worker_lease_reaper, WorkerLeaseReaper)
        assert app.state.worker_lease_reaper_task.done() is False
        assert app.state.worker_lease_reaper_stop_event.is_set() is False
        assert app.state.settings.worker_reaper_batch_size == 7
        await asyncio.sleep(0)

    assert app.state.worker_lease_reaper_stop_event.is_set() is True
    assert app.state.worker_lease_reaper_task.done() is True
    assert app.state.worker_lease_reaper_task.exception() is None
    with pytest.raises(EventStoreError, match="已关闭"):
        app.state.event_store.list_events(UUID("00000000-0000-0000-0000-000000000001"))


@pytest.mark.asyncio
async def test_health_route_returns_minimal_status() -> None:
    app = create_app()
    health_route = next(route for route in app.routes if getattr(route, "path", None) == "/health")

    response = await health_route.endpoint()

    assert response.status == "ok"
    assert response.model_dump() == {"status": "ok"}


def test_api_settings_reject_invalid_worker_reaper_limits() -> None:
    with pytest.raises(ValidationError):
        ForgeApiSettings(worker_reaper_interval_seconds=0)
    with pytest.raises(ValidationError):
        ForgeApiSettings(worker_reaper_batch_size=1001)
    with pytest.raises(ValidationError):
        ForgeApiSettings(database_path="   ")
