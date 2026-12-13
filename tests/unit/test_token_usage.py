"""Token 用量数据模型的独立单元测试。"""

import pytest
from pydantic import ValidationError

from forge.models import TokenUsage


def test_token_usage_defaults_to_unknown_counts() -> None:
    usage = TokenUsage()

    assert usage.input_tokens is None
    assert usage.output_tokens is None


def test_token_usage_accepts_partial_values() -> None:
    usage = TokenUsage(input_tokens=12)

    assert usage.input_tokens == 12
    assert usage.output_tokens is None


def test_token_usage_distinguishes_unknown_from_known_zero() -> None:
    usage = TokenUsage(input_tokens=0, output_tokens=None)

    assert usage.input_tokens == 0
    assert usage.output_tokens is None


@pytest.mark.parametrize("field", ["input_tokens", "output_tokens"])
def test_token_usage_rejects_negative_counts(field: str) -> None:
    with pytest.raises(ValidationError):
        TokenUsage(**{field: -1})


@pytest.mark.parametrize("field", ["input_tokens", "output_tokens"])
def test_token_usage_rejects_boolean_counts(field: str) -> None:
    with pytest.raises(ValidationError):
        TokenUsage(**{field: True})


def test_token_usage_is_immutable() -> None:
    usage = TokenUsage(input_tokens=12)

    with pytest.raises(ValidationError):
        usage.input_tokens = 13  # type: ignore[misc]


def test_token_usage_is_json_serializable() -> None:
    usage = TokenUsage(input_tokens=12, output_tokens=0)

    restored = TokenUsage.model_validate_json(usage.model_dump_json())

    assert restored == usage
