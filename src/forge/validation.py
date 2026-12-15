"""跨模块复用的基础数据校验函数。"""

from datetime import UTC, datetime

# 机器可读错误码会写入数据库和事件协议，长度与格式需要保持稳定。
MACHINE_CODE_MAX_LENGTH = 64
# 统一使用小写 snake_case，避免同一错误在不同模块出现多种拼写。
MACHINE_CODE_PATTERN = r"^[a-z][a-z0-9_]*$"


def normalize_utc_timestamp(value: datetime, field_name: str) -> datetime:
    """拒绝无时区时间，并将有效时间统一转换为 UTC。"""
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{field_name} 必须包含时区信息")
    return value.astimezone(UTC)


def validate_non_blank(value: str, field_name: str, *, message: str | None = None) -> str:
    """拒绝空白文本，但保留原始字符串内容。"""
    if not value.strip():
        raise ValueError(message or f"{field_name} 不能为空")
    return value


def validate_trimmed_name(value: str, label: str = "工具名称") -> str:
    """校验名称非空且不包含首尾空白。"""
    if not value.strip():
        raise ValueError(f"{label}不能为空")
    if value != value.strip():
        raise ValueError(f"{label}不能包含首尾空白")
    return value


def validate_optional_non_blank(value: str | None, field_name: str) -> str | None:
    """可选字符串存在时必须包含非空白字符。"""
    if value is not None and not value.strip():
        raise ValueError(f"{field_name} 不能是空白字符串")
    return value


def validate_limit(name: str, value: int, minimum: int, maximum: int) -> None:
    if isinstance(value, bool) or not isinstance(value, int) or not minimum <= value <= maximum:
        raise ValueError(f"{name} 必须是 {minimum} 到 {maximum} 之间的整数")
