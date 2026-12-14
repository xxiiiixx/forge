"""工作区管理 API 的主体隔离、目录授权和 fail-closed 测试。"""

from pathlib import Path
from uuid import UUID

import pytest
from fastapi import HTTPException
from pydantic import ValidationError
from starlette.requests import Request

from forge.api import (
    ForgeApiSettings,
    WorkspaceRegistrationRequest,
    create_app,
)
from forge.api.workspaces import create_workspace_router
from forge.persistence import SQLiteEventStore, SQLiteRuntimeStore
from forge.workspaces import WorkspaceRegistry


def get_route(router_or_app, path: str, method: str = "GET"):
    """按 HTTP 方法和路径查找 API endpoint。"""
    return next(
        route
        for route in router_or_app.routes
        if getattr(route, "path", None) == path and method in getattr(route, "methods", set())
    )


def make_request(app, path: str, method: str = "GET") -> Request:
    """创建直接调用路由 endpoint 所需的最小 ASGI Request。"""
    return Request(
        {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": method,
            "scheme": "http",
            "path": path,
            "raw_path": path.encode("utf-8"),
            "query_string": b"",
            "headers": [],
            "client": ("test-client", 12345),
            "server": ("test-server", 80),
            "app": app,
        }
    )


def make_app(
    database: Path,
    *,
    principal: str = "alice",
    registry_provider=None,
    registration_authorizer=None,
    access_authorizer=None,
):
    """创建绑定测试宿主认证和工作区依赖的应用。"""
    return create_app(
        ForgeApiSettings(database_path=database),
        principal_resolver=lambda request: principal,
        workspace_registry_provider=registry_provider,
        workspace_registration_authorizer=registration_authorizer,
        workspace_access_authorizer=access_authorizer,
    )


def allow_workspace_access(principal, workspace, store) -> bool:
    """测试宿主允许当前主体访问工作区。"""
    return True


def deny_workspace_registration(principal, path) -> bool:
    """测试宿主拒绝登记任何目录。"""
    return False


def persistent_registry_provider():
    """返回按主体缓存且共享应用 SQLiteRuntimeStore 的 Registry 提供器。"""
    registries: dict[str, WorkspaceRegistry] = {}

    def provide(principal: str, store: SQLiteRuntimeStore) -> WorkspaceRegistry:
        registry = registries.get(principal)
        if registry is None:
            registry = WorkspaceRegistry(runtime_store=store, owner_id=principal)
            registries[principal] = registry
        return registry

    return provide, registries


@pytest.mark.asyncio
async def test_workspace_routes_fail_closed_without_host_dependencies(tmp_path) -> None:
    router = create_workspace_router(
        principal_resolver=None,
        registry_provider=None,
        registration_authorizer=None,
        access_authorizer=None,
    )
    app = create_app(ForgeApiSettings(database_path=tmp_path / "api.db"))
    assert "/workspaces" in app.openapi()["paths"]
    assert "/workspaces/{workspace_id}" in app.openapi()["paths"]
    route = get_route(router, "/workspaces")

    async with app.router.lifespan_context(app):
        with pytest.raises(HTTPException) as error:
            await route.endpoint(request=make_request(app, "/workspaces"))

    assert error.value.status_code == 503


@pytest.mark.asyncio
async def test_workspace_provider_must_bind_registry_to_authenticated_owner_and_store(
    tmp_path,
) -> None:
    def wrong_owner(principal: str, store: SQLiteRuntimeStore) -> WorkspaceRegistry:
        return WorkspaceRegistry(runtime_store=store, owner_id="bob")

    access_authorizer = allow_workspace_access
    router = create_workspace_router(
        principal_resolver=lambda request: "alice",
        registry_provider=wrong_owner,
        registration_authorizer=None,
        access_authorizer=access_authorizer,
    )
    app = make_app(
        tmp_path / "wrong-owner.db",
        registry_provider=wrong_owner,
        access_authorizer=access_authorizer,
    )
    route = get_route(router, "/workspaces")

    async with app.router.lifespan_context(app):
        with pytest.raises(HTTPException) as error:
            await route.endpoint(request=make_request(app, "/workspaces"))

    assert error.value.status_code == 503


@pytest.mark.asyncio
async def test_workspace_provider_must_use_the_application_runtime_store(tmp_path) -> None:
    other_stores: list[SQLiteEventStore] = []

    def wrong_store(principal: str, store: SQLiteRuntimeStore) -> WorkspaceRegistry:
        event_store = SQLiteEventStore(tmp_path / "other.db")
        other_stores.append(event_store)
        other_runtime_store = SQLiteRuntimeStore(event_store)
        return WorkspaceRegistry(
            runtime_store=other_runtime_store,
            owner_id=principal,
        )

    access_authorizer = allow_workspace_access
    router = create_workspace_router(
        principal_resolver=lambda request: "alice",
        registry_provider=wrong_store,
        registration_authorizer=None,
        access_authorizer=access_authorizer,
    )
    app = make_app(
        tmp_path / "app.db",
        registry_provider=wrong_store,
        access_authorizer=access_authorizer,
    )
    route = get_route(router, "/workspaces")

    try:
        async with app.router.lifespan_context(app):
            with pytest.raises(HTTPException) as error:
                await route.endpoint(request=make_request(app, "/workspaces"))
        assert error.value.status_code == 503
    finally:
        for event_store in other_stores:
            event_store.close()


@pytest.mark.asyncio
async def test_registration_requires_host_path_authorization_and_leaves_no_record(
    tmp_path,
) -> None:
    root = tmp_path / "private"
    root.mkdir()
    provider, _ = persistent_registry_provider()
    registration_authorizer = deny_workspace_registration
    access_authorizer = allow_workspace_access
    router = create_workspace_router(
        principal_resolver=lambda request: "alice",
        registry_provider=provider,
        registration_authorizer=registration_authorizer,
        access_authorizer=access_authorizer,
    )
    app = make_app(
        tmp_path / "denied-registration.db",
        registry_provider=provider,
        registration_authorizer=registration_authorizer,
        access_authorizer=access_authorizer,
    )
    route = get_route(router, "/workspaces", "POST")

    async with app.router.lifespan_context(app):
        with pytest.raises(HTTPException) as error:
            await route.endpoint(
                payload=WorkspaceRegistrationRequest(root_path=str(root)),
                request=make_request(app, "/workspaces", "POST"),
            )
        assert app.state.runtime_store.list_workspace_registrations("alice") == ()

    assert error.value.status_code == 403


@pytest.mark.asyncio
async def test_workspace_registration_list_and_unregistration_use_owner_scoped_registry(
    tmp_path,
) -> None:
    root = tmp_path / "project"
    root.mkdir()
    provider, registries = persistent_registry_provider()
    authorized_paths: list[Path] = []

    def registration_authorizer(principal: str, path: Path) -> bool:
        authorized_paths.append(path)
        return principal == "alice" and path == root.resolve()

    def access_authorizer(principal, workspace, store) -> bool:
        return principal == "alice" and workspace.name != "Hidden"

    router = create_workspace_router(
        principal_resolver=lambda request: "alice",
        registry_provider=provider,
        registration_authorizer=registration_authorizer,
        access_authorizer=access_authorizer,
    )
    app = make_app(
        tmp_path / "workspace-api.db",
        registry_provider=provider,
        registration_authorizer=registration_authorizer,
        access_authorizer=access_authorizer,
    )
    register_route = get_route(router, "/workspaces", "POST")
    list_route = get_route(router, "/workspaces")
    delete_route = get_route(router, "/workspaces/{workspace_id}", "DELETE")

    async with app.router.lifespan_context(app):
        created = await register_route.endpoint(
            payload=WorkspaceRegistrationRequest(
                root_path=str(root),
                name="Project",
            ),
            request=make_request(app, "/workspaces", "POST"),
        )
        assert created.name == "Project"
        assert created.root_path == str(root.resolve())
        assert authorized_paths == [root.resolve()]

        registry = registries["alice"]
        hidden_root = tmp_path / "hidden"
        hidden_root.mkdir()
        hidden = registry.register(hidden_root, name="Hidden")

        visible = await list_route.endpoint(
            request=make_request(app, "/workspaces")
        )
        assert [item.workspace_id for item in visible.workspaces] == [
            created.workspace_id
        ]

        with pytest.raises(HTTPException) as hidden_error:
            await delete_route.endpoint(
                workspace_id=hidden.workspace_id,
                request=make_request(
                    app,
                    f"/workspaces/{hidden.workspace_id}",
                    "DELETE",
                ),
            )
        assert hidden_error.value.status_code == 404

        removed = await delete_route.endpoint(
            workspace_id=created.workspace_id,
            request=make_request(
                app,
                f"/workspaces/{created.workspace_id}",
                "DELETE",
            ),
        )
        assert removed.workspace_id == created.workspace_id
        assert removed.unregistered is True

        remaining = await list_route.endpoint(
            request=make_request(app, "/workspaces")
        )
        assert remaining.workspaces == ()
        records = app.state.runtime_store.list_workspace_registrations(
            "alice",
            include_unregistered=True,
        )
        assert len(records) == 2
        removed_record = next(
            record for record in records if record.workspace_id == created.workspace_id
        )
        assert removed_record.unregistered_at is not None

    assert isinstance(created.workspace_id, UUID)


@pytest.mark.asyncio
async def test_registration_rejects_directory_replacement_between_authorization_and_insert(
    tmp_path,
) -> None:
    root = tmp_path / "project"
    root.mkdir()
    backup = tmp_path / "project-before-replacement"
    provider, registries = persistent_registry_provider()

    def replace_directory(principal: str, authorized_path: Path) -> bool:
        root.rename(backup)
        root.mkdir()
        return authorized_path == root.resolve()

    access_authorizer = allow_workspace_access
    router = create_workspace_router(
        principal_resolver=lambda request: "alice",
        registry_provider=provider,
        registration_authorizer=replace_directory,
        access_authorizer=access_authorizer,
    )
    app = make_app(
        tmp_path / "workspace-race.db",
        registry_provider=provider,
        registration_authorizer=replace_directory,
        access_authorizer=access_authorizer,
    )
    route = get_route(router, "/workspaces", "POST")

    async with app.router.lifespan_context(app):
        with pytest.raises(HTTPException) as error:
            await route.endpoint(
                payload=WorkspaceRegistrationRequest(root_path=str(root)),
                request=make_request(app, "/workspaces", "POST"),
            )

        assert error.value.status_code == 409
        assert registries["alice"].list() == ()
        records = app.state.runtime_store.list_workspace_registrations(
            "alice",
            include_unregistered=True,
        )
        assert len(records) == 1
        assert records[0].unregistered_at is not None


def test_workspace_registration_request_rejects_relative_paths() -> None:
    with pytest.raises(ValidationError):
        WorkspaceRegistrationRequest(root_path="relative/project")


def test_workspace_router_requires_callable_dependencies() -> None:
    with pytest.raises(TypeError):
        create_workspace_router(
            principal_resolver=object(),
            registry_provider=None,
            registration_authorizer=None,
            access_authorizer=None,
        )
