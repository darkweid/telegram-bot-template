from decimal import Decimal

from pydantic import BaseModel
import pytest

from src.core.llm.structured import combine_usage
from src.core.llm.types import LLMMessage, LLMRequest, LLMUsage, WebSearch
from tests.fakes.llm import FakeLLMClient


def test_combined_usage_adds_web_searches() -> None:
    """A repaired call ran both requests; searches of either are billed."""
    first = LLMUsage(1, 1, cost_usd=Decimal("0.01"), web_searches=2)
    second = LLMUsage(1, 1, cost_usd=Decimal("0.02"), web_searches=3)

    assert combine_usage(first, second).web_searches == 5


class Answer(BaseModel):
    kcal: int


async def test_the_fake_refuses_a_structured_search() -> None:
    """Handler tests run on the fake: it must refuse what the adapters do,
    or a caller's mistake passes every test and fails in production."""
    request = LLMRequest(
        purpose="test",
        messages=(LLMMessage(role="user", content="oat"),),
        web_search=WebSearch(max_uses=1),
    )

    with pytest.raises(ValueError, match="web_search"):
        await FakeLLMClient().structured(request, Answer)
