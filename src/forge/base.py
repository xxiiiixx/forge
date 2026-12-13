"""Forge 内部不可变数据模型的统一基类。"""

from pydantic import BaseModel, ConfigDict


class ImmutableModel(BaseModel):
    """拒绝未知字段，并在创建后禁止修改模型字段。"""

    model_config = ConfigDict(
        extra="forbid",  # 拒绝协议之外的字段，避免拼写错误或未知数据被静默接受。
        frozen=True,  # 禁止创建后重新赋值，保证状态快照的字段不可变。
    )
