"""审批请求绑定的数据模型。"""

from uuid import UUID

from pydantic import Field, field_validator

from forge.base import ImmutableModel
from forge.validation import validate_trimmed_name


class PermissionRequestBinding(ImmutableModel):
    """将一次待审批请求绑定到运行、工具调用、参数和策略版本。

    该对象只是审批请求的不可变指纹，不代表审批已经通过，也不能单独作为授权凭据。
    """

    run_id: UUID = Field(description="所属运行任务")
    tool_call_id: UUID = Field(description="Forge 内部工具调用 ID")
    tool_name: str = Field(min_length=1, max_length=256, description="工具名称")
    arguments_sha256: str = Field(
        min_length=64,
        max_length=64,
        pattern="^[0-9a-f]{64}$",
        description="规范化 JSON 参数的 SHA-256",
    )
    workspace_id: UUID | None = Field(
        default=None,
        description="参数中可解析的工作区 ID；完整参数摘要仍是最终绑定依据",
    )
    policy_id: UUID = Field(description="作出决策时的策略快照 ID")
    policy_version: int = Field(gt=0, strict=True, description="作出决策时的策略版本")

    @field_validator("tool_name")
    @classmethod
    def validate_tool_name(cls, value: str) -> str:
        """工具名称必须规范化且不能包含首尾空白。"""
        return validate_trimmed_name(value)
