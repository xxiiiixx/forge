"""工具参数和工具定义使用同一套 JSON 不可变表示。"""

from collections.abc import Mapping
from math import isfinite
from types import MappingProxyType
from typing import Any


def freeze_json(value: Any, label: str) -> Any:
    """递归冻结 JSON 对象，并拒绝 JSON 不支持的非有限浮点数。"""
    if isinstance(value, Mapping):
        return MappingProxyType({key: freeze_json(item, label) for key, item in value.items()})
    if isinstance(value, (list, tuple)):
        return tuple(freeze_json(item, label) for item in value)
    if isinstance(value, float) and not isfinite(value):
        raise ValueError(f"{label}中的浮点数必须是有限值")
    return value


def thaw_json(value: Any) -> Any:
    """将内部不可变 JSON 容器转换为可独立修改的字典和列表。"""
    if isinstance(value, Mapping):
        return {key: thaw_json(item) for key, item in value.items()}
    if isinstance(value, (tuple, list)):
        return [thaw_json(item) for item in value]
    return value
