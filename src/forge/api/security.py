"""本地 API 的 Bearer Token 认证与请求来源防护。"""

import hmac
from collections.abc import Awaitable, Callable
from ipaddress import ip_address
from secrets import token_urlsafe
from urllib.parse import urlsplit

from fastapi import HTTPException, Request
from pydantic import SecretStr
from starlette.datastructures import Headers
from starlette.responses import JSONResponse

from forge.persistence import SQLiteRuntimeStore
from forge.validation import validate_trimmed_name


def generate_api_token() -> str:
    """生成适合本地安装使用的高熵随机 API Token；调用方负责安全保存。"""
    return token_urlsafe(32)


def create_bearer_principal_resolver(
    api_token: SecretStr,
) -> Callable[[Request], str]:
    """创建固定本地主体的 Bearer Token 认证器。"""
    if not isinstance(api_token, SecretStr):
        raise TypeError("api_token 必须是 SecretStr")
    expected = api_token.get_secret_value()
    if len(expected) < 32 or expected != expected.strip():
        raise ValueError("api_token 必须至少包含 32 个非空白字符")

    def resolve_principal(request: Request) -> str:
        """使用常量时间比较验证 Authorization 头。"""
        authorization = request.headers.get("authorization", "")
        scheme, separator, supplied = authorization.partition(" ")
        if (
            scheme.casefold() != "bearer"
            or not separator
            or not supplied
            or supplied != supplied.strip()
            or not hmac.compare_digest(supplied, expected)
        ):
            raise HTTPException(
                status_code=401,
                detail="身份认证失败",
                headers={"WWW-Authenticate": "Bearer"},
            )
        return "local-user"

    return resolve_principal


def authorize_local_run(
    principal: str,
    run_id,
    runtime_store: SQLiteRuntimeStore,
) -> bool:
    """单用户本地模式只允许本地 Token 主体访问本机数据库中的运行。"""
    if principal != "local-user":
        return False
    return runtime_store.get_run(run_id) is not None


class LocalApiSecurityMiddleware:
    """拒绝非白名单 Host 和 Origin，降低 DNS 重绑定及跨站请求风险。"""

    def __init__(
        self,
        app,
        *,
        allowed_hosts: tuple[str, ...],
        allowed_origins: tuple[str, ...],
    ) -> None:
        self.app = app
        self.allowed_hosts = frozenset(host.casefold().rstrip(".") for host in allowed_hosts)
        self.allowed_origins = frozenset(allowed_origins)

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] not in {"http", "websocket"}:
            await self.app(scope, receive, send)
            return

        headers = Headers(scope=scope)
        host_header = headers.get("host", "")
        try:
            parsed_host = urlsplit(f"//{host_header}")
            hostname = parsed_host.hostname
        except ValueError:
            hostname = None

        origin = headers.get("origin")
        host_allowed = (
            hostname is not None
            and not parsed_host.username
            and not parsed_host.password
            and hostname.casefold().rstrip(".") in self.allowed_hosts
        )
        origin_allowed = origin is None or origin in self.allowed_origins
        if not host_allowed or not origin_allowed:
            if scope["type"] == "websocket":
                await send({"type": "websocket.close", "code": 1008})
                return
            response = JSONResponse(
                status_code=400 if not host_allowed else 403,
                content={
                    "detail": (
                        "Invalid Host header"
                        if not host_allowed
                        else "Origin not allowed"
                    )
                },
            )
            await response(scope, receive, send)
            return

        await self.app(scope, receive, send)
