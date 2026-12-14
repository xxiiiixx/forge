"""FastAPI 宿主配置。"""

from pathlib import Path

from pydantic import Field, field_validator

from forge.base import ImmutableModel


class ForgeApiSettings(ImmutableModel):
    """API 数据库和后台 Worker 回收器配置。"""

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

    @field_validator("database_path", mode="before")
    @classmethod
    def validate_database_path(cls, value: object) -> object:
        """拒绝空路径，避免意外将当前目录当作数据库文件。"""
        if isinstance(value, str) and not value.strip():
            raise ValueError("database_path 不能为空")
        return value
