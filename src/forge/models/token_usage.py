"""定义可在模型响应与运行状态之间复用的 Token 用量模型。"""

from pydantic import Field

from forge.base import ImmutableModel


class TokenUsage(ImmutableModel):
    """输入与输出 Token 用量；None 表示未知，0 表示已知没有消耗。"""

    input_tokens: int | None = Field(
        default=None,
        ge=0,
        strict=True,
        description="输入 Token 数；未知时为空，已知为零时填写 0",
    )
    output_tokens: int | None = Field(
        default=None,
        ge=0,
        strict=True,
        description="输出 Token 数；未知时为空，已知为零时填写 0",
    )
