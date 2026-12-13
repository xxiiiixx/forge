"""Forge 内部不可变数据模型的统一基类。"""

from pydantic import BaseModel, ConfigDict


class ImmutableModel(BaseModel):
    """拒绝未知字段，并在创建后禁止修改模型字段。"""

    model_config = ConfigDict(extra="forbid", frozen=True)
