from decimal import Decimal

from src.core.llm.structured import combine_usage
from src.core.llm.types import LLMUsage


def test_combined_usage_adds_web_searches() -> None:
    """A repaired call ran both requests; searches of either are billed."""
    first = LLMUsage(1, 1, cost_usd=Decimal("0.01"), web_searches=2)
    second = LLMUsage(1, 1, cost_usd=Decimal("0.02"), web_searches=3)

    assert combine_usage(first, second).web_searches == 5
