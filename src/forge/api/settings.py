"""FastAPI 宿主配置。"""

import re
from ipaddress import ip_address
from pathlib import Path
from urllib.parse import urlsplit

from pydantic import Field, SecretStr, field_validator

from forge.base import ImmutableModel
from forge.validation import validate_trimmed_name


class ForgeApiSettings(ImmutableModel):
    """API 数据库、Worker 回收器和本地 API 安全配置。"""

    database_path: Path = Field(
        default=Path("forge.sqlite3"),
        description="SQLite 数据库文件路径；应用启动时才打开",
    )
    worker_reaper_interval_seconds: float = Field(
        default=5.0,
        gt=0,
        strict=True,
        description="Worker 租约回收后台循环的扫描间隔",
    )
    worker_reaper_batch_size: int = Field(
        default=100,
        ge=1,
        le=1000,
        strict=True,
        description="每轮最多回收的失联运行数量",
    )
    api_token: SecretStr | None = Field(
        default=None,
        description="可选本地 Bearer Token；未配置时不启用内置本地认证",
    )
    allowed_hosts: tuple[str, ...] = Field(
        default=("127.0.0.1", "localhost", "::1"),
        description="允许访问 API 的 Host 主机名；默认仅允许回环地址",
    )
    allowed_origins: tuple[str, ...] = Field(
        default=(),
        description="浏览器来源白名单；空集合表示拒绝所有带 Origin 的请求",
    )

    @field_validator("database_path", mode="before")
    @classmethod
    def validate_database_path(cls, value: object) -> object:
        """拒绝空路径，避免意外将当前目录当作数据库文件。"""
        if isinstance(value, str) and not value.strip():
            raise ValueError("database_path 不能为空")
        return value

    @field_validator("api_token")
    @classmethod
    def validate_api_token(cls, value: SecretStr | None) -> SecretStr | None:
        """要求配置的 Token 具备足够熵，且不包含首尾空白。"""
        if value is None:
            return None
        secret = value.get_secret_value()
        if len(secret) < 32 or secret != secret.strip():
            raise ValueError("api_token 必须至少包含 32 个非空白字符")
        return value

    @field_validator("allowed_hosts")
    @classmethod
    def validate_allowed_hosts(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        """只接受明确的主机名或 IP，不允许通配符。"""
        if not value:
            raise ValueError("allowed_hosts 不能为空")
        normalized: list[str] = []
        for raw_host in value:
            host = validate_trimmed_name(raw_host, "allowed_host").casefold().rstrip(".")
            if not host or "*" in host:
                raise ValueError("allowed_hosts 必须是明确的主机名或 IP 地址")
            try:
                ip_address(host)
            except ValueError:
                if any(char in host for char in "/\\@:#"):
                    raise ValueError("allowed_hosts 必须是明确的主机名或 IP 地址")
                labels = host.split(".")
                if any(
                    not re.fullmatch(
                        r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?",
                        label,
                    )
                    for label in labels
                ):
                    raise ValueError("allowed_hosts 包含无效主机名") from None
            normalized.append(host)
        if len(normalized) != len(set(normalized)):
            raise ValueError("allowed_hosts 不能包含重复项")
        return tuple(normalized)

    @field_validator("allowed_origins")
    @classmethod
    def validate_allowed_origins(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        """来源必须是规范化的 HTTP(S) origin，不接受路径、查询或片段。"""
        normalized: list[str] = []
        for raw_origin in value:
            origin = validate_trimmed_name(raw_origin, "allowed_origin")
            parsed = urlsplit(origin)
            try:
                _ = parsed.port
            except ValueError:
                raise ValueError("allowed_origins 包含无效端口") from None
            if (
                parsed.scheme not in {"http", "https"}
                or not parsed.hostname
                or parsed.username is not None
                or parsed.password is not None
                or parsed.path not in {"", "/"}
                or parsed.query
                or parsed.fragment
            ):
                raise ValueError("allowed_origins 必须是规范化的 HTTP(S) origin")
            expected = f"{parsed.scheme.lower()}://{parsed.netloc.lower()}"
            if origin != expected:
                raise ValueError("allowed_origins 必须使用小写主机名且不能包含尾随斜杠")
            normalized.append(origin)
        if len(normalized) != len(set(normalized)):
            raise ValueError("allowed_origins 不能包含重复项")
        return tuple(normalized)
