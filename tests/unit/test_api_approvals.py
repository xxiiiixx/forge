"""审批 API 的宿主认证、资源授权和身份注入测试。"""

from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from forge.api import ApprovalDecisionRequest, ForgeApiSettings, create_app
from forge.models import PermissionRequestBinding, RunStatus
from forge.persistence import StoredToolApproval, ToolApprovalStatus


class FakeApprovalStore:
    """只提供审批 API 读取所需接口的测试仓储。"""

    def __init__(self, run_id, approvals=()):
        self.run_id = run_id
        self.approvals = tuple(approvals)

    def list_tool_approvals(self, run_id):
        if run_id != self.run_id:
            from forge.persistence import RunNotFoundError

            raise RunNotFoundError("run missing")
        return self.approvals


class FakeRuntime:
    """记录 API 传入的审批决定，不执行模型或工具。"""

    def __init__(self, run_id):
        self.run_id = run_id
        self.calls = []

    async def resolve_tool_approval(
        self,
        run_id,
        approval_id,
        *,
        approved,
        reviewer_id,
    ):
        self.calls.append((run_id, approval_id, approved, reviewer_id))
        return SimpleNamespace(
            state=SimpleNamespace(
                run_id=run_id,
                status=RunStatus.WAITING_FOR_APPROVAL,
                revision=8,
                pending_approvals=(),
                tool_result_count=2,
            )
        )


def get_route(app, path: str):
    """按实际注册路径查找路由，并在缺失时输出完整路径列表。"""
    paths = [getattr(item, "path", None) for item in app.routes]
    route = next(
        (item for item in app.routes if getattr(item, "path", None) == path),
        None,
    )
    assert route is not None, f"missing route {path!r}; registered paths={paths!r}"
    return route


def make_request(app, path: str) -> Request:
    """创建直接调用路由 endpoint 所需的最小 ASGI Request。"""
    return Request(
        {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "GET",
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


def make_approval(run_id) -> StoredToolApproval:
    """构造不包含原始工具参数的待审批账本记录。"""
    binding = PermissionRequestBinding(
        run_id=run_id,
        tool_call_id=uuid4(),
        tool_name="workspace.write_file",
        arguments_sha256="a" * 64,
        policy_id=uuid4(),
        policy_version=4,
    )
    return StoredToolApproval(
        approval_id=uuid4(),
        binding=binding,
        status=ToolApprovalStatus.PENDING,
        created_at=datetime.now(UTC),
    )


@pytest.mark.asyncio
async def test_approval_routes_fail_closed_without_host_authentication(tmp_path) -> None:
    app = create_app(ForgeApiSettings(database_path=tmp_path / "api.db"))
    run_id = uuid4()
    route = get_route(app, "/runs/{run_id}/approvals")

    async with app.router.lifespan_context(app):
        with pytest.raises(HTTPException) as error:
            await route.endpoint(
                run_id=run_id,
                request=make_request(app, f"/runs/{run_id}/approvals"),
            )

    assert error.value.status_code == 503


@pytest.mark.asyncio
async def test_list_approvals_requires_authorized_principal_and_returns_safe_summary(
    tmp_path,
) -> None:
    run_id = uuid4()
    approval = make_approval(run_id)
    principals: list[str] = []
    app = create_app(
        ForgeApiSettings(database_path=tmp_path / "api.db"),
        principal_resolver=lambda request: "user:alice",
        run_authorizer=lambda principal, requested_run, store: (
            principals.append(principal) or requested_run == run_id
        ),
    )
    route = next(
        item
        for item in app.routes
        if getattr(item, "path", None) == "/runs/{run_id}/approvals"
    )

    async with app.router.lifespan_context(app):
        app.state.runtime_store = FakeApprovalStore(run_id, (approval,))
        response = await route.endpoint(
            run_id=run_id,
            request=make_request(app, f"/runs/{run_id}/approvals"),
        )

    assert principals == ["user:alice"]
    assert response.run_id == run_id
    assert len(response.approvals) == 1
    item = response.approvals[0]
    assert item.approval_id == approval.approval_id
    assert item.tool_call_id == approval.binding.tool_call_id
    assert item.tool_name == "workspace.write_file"
    assert item.policy_version == 4
    assert item.status == ToolApprovalStatus.PENDING
    assert not hasattr(item, "arguments_sha256")


@pytest.mark.asyncio
async def test_approval_decision_uses_authenticated_principal_not_request_body(tmp_path) -> None:
    run_id = uuid4()
    approval_id = uuid4()
    runtime = FakeRuntime(run_id)
    app = create_app(
        ForgeApiSettings(database_path=tmp_path / "api.db"),
        principal_resolver=lambda request: "authenticated:reviewer-7",
        run_authorizer=lambda principal, requested_run, store: principal.startswith(
            "authenticated:"
        ),
        runtime_provider=lambda principal, requested_run: runtime,
    )
    route = get_route(app, "/runs/{run_id}/approvals/{approval_id}")

    async with app.router.lifespan_context(app):
        app.state.runtime_store = FakeApprovalStore(run_id)
        response = await route.endpoint(
            run_id=run_id,
            approval_id=approval_id,
            payload=ApprovalDecisionRequest(approved=True),
            request=make_request(app, f"/runs/{run_id}/approvals/{approval_id}"),
        )

    assert runtime.calls == [
        (run_id, approval_id, True, "authenticated:reviewer-7")
    ]
    assert response.status == RunStatus.WAITING_FOR_APPROVAL.value
    assert response.revision == 8
    assert response.pending_approval_count == 0
    assert response.tool_result_count == 2


@pytest.mark.asyncio
async def test_approval_routes_hide_runs_denied_by_host_access_policy(tmp_path) -> None:
    run_id = uuid4()
    app = create_app(
        ForgeApiSettings(database_path=tmp_path / "api.db"),
        principal_resolver=lambda request: "user:alice",
        run_authorizer=lambda principal, requested_run, store: False,
    )
    route = next(
        item
        for item in app.routes
        if getattr(item, "path", None) == "/runs/{run_id}/approvals"
    )

    async with app.router.lifespan_context(app):
        app.state.runtime_store = FakeApprovalStore(run_id)
        with pytest.raises(HTTPException) as error:
            await route.endpoint(
                run_id=run_id,
                request=make_request(app, f"/runs/{run_id}/approvals"),
            )

    assert error.value.status_code == 404
