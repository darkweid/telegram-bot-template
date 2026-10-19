from decimal import Decimal
import logging
from typing import Any

from pydantic import BaseModel
import pytest

from src.core.llm.enums import ModelTier
from src.core.llm.errors import LLMOutputError, LLMRefused, LLMUnavailable
from src.core.llm.providers.anthropic import AnthropicLLMClient
from src.core.llm.types import (
    LLMMessage,
    LLMRequest,
    TextBlock,
    WebSearch,
    WebSource,
)
from src.core.llm.usage.pricing import PricingTable
from tests.helpers.llm_bodies import (
    anthropic_cited_text,
    anthropic_message,
    anthropic_search_error,
    anthropic_search_result,
    anthropic_server_tool_use,
    anthropic_text,
)
from tests.helpers.llm_server import ScriptedLLMServer
from tests.helpers.logs import captured_logs

MODELS = {ModelTier.MEDIUM: "claude-sonnet-5-5"}
ASK = LLMMessage(role="user", content="oat milk barista")
OAT = ("https://www.example.com/oat-barista", "Oat Barista 1.5%")
SOY = ("https://shop.example.org/soy", "Soy drink")


def request(**overrides: Any) -> LLMRequest:
    fields: dict[str, Any] = {
        "purpose": "research",
        "messages": [ASK],
        "web_search": WebSearch(max_uses=3),
    }
    fields.update(overrides)
    return LLMRequest(**fields)


@pytest.fixture
def server() -> ScriptedLLMServer:
    return ScriptedLLMServer()


def make_client(server: ScriptedLLMServer) -> AnthropicLLMClient:
    return AnthropicLLMClient(
        api_key="sk-ant-not-real",
        models=MODELS,
        pricing=PricingTable(),
        timeout_seconds=7.0,
        max_retries=0,
        http_client=server.http_client(),
    )


def searched(*extra: dict[str, Any], **message: Any) -> dict[str, Any]:
    message.setdefault("web_search_requests", 1)
    return anthropic_message(
        anthropic_server_tool_use("oat milk barista"),
        anthropic_search_result([OAT, SOY]),
        *extra,
        **message,
    )


async def test_the_search_tool_goes_out_with_the_request(
    server: ScriptedLLMServer,
) -> None:
    """Only `direct` calls are allowed: the 2026 tool otherwise runs its
    searches through code execution, a second billed tool."""
    server.reply(anthropic_message(anthropic_text("ok")))

    await make_client(server).complete(request())

    body = server.bodies()[0]
    assert body["tools"][-1] == {
        "type": "web_search_20260209",
        "name": "web_search",
        "max_uses": 3,
        "allowed_callers": ["direct"],
    }
    assert "tool_choice" not in body


async def test_allowed_domains_go_out_when_named(server: ScriptedLLMServer) -> None:
    server.reply(anthropic_message(anthropic_text("ok")))

    await make_client(server).complete(
        request(web_search=WebSearch(max_uses=1, allowed_domains=("example.com",)))
    )

    assert server.bodies()[0]["tools"][-1]["allowed_domains"] == ["example.com"]


async def test_search_results_become_sources(server: ScriptedLLMServer) -> None:
    """A caller checks a page the model names against what was found; a URL
    cited and returned is still one page."""
    server.reply(searched(anthropic_cited_text("4 g fat", *OAT)))

    response = await make_client(server).complete(request())

    assert response.sources == (WebSource(*OAT), WebSource(*SOY))
    assert response.text == "4 g fat"


async def test_server_blocks_go_back_unchanged(server: ScriptedLLMServer) -> None:
    """The API checks the encrypted content of a result it gets back; a
    changed block fails the next step of a tool loop."""
    first = searched(anthropic_text("Found it."))
    server.reply(first)
    server.reply(anthropic_message(anthropic_text("ok")))
    client = make_client(server)

    response = await client.complete(request())
    await client.complete(
        request(
            messages=[
                ASK,
                response.assistant_turn,
                LLMMessage(role="user", content="and per 100 g?"),
            ]
        )
    )

    sent = server.bodies()[1]["messages"][1]["content"]
    assert sent[:2] == first["content"][:2]


async def test_a_server_tool_it_never_asked_for_is_dropped(
    server: ScriptedLLMServer,
) -> None:
    server.reply(
        anthropic_message(
            {
                "type": "web_fetch_tool_result",
                "tool_use_id": "srvtoolu_2",
                "content": {
                    "type": "web_fetch_tool_error",
                    "error_code": "unavailable",
                },
            },
            anthropic_text("ok"),
        )
    )

    response = await make_client(server).complete(request())

    assert response.content == [TextBlock("ok")]


async def test_a_search_error_is_an_answer_without_sources(
    server: ScriptedLLMServer,
) -> None:
    """A failed search comes inside a 200: the model answers without it, and
    the block still belongs in the history."""
    server.reply(
        anthropic_message(
            anthropic_server_tool_use("oat"),
            anthropic_search_error("max_uses_exceeded"),
            anthropic_text("Nothing found."),
        )
    )

    response = await make_client(server).complete(request())

    assert response.sources == ()
    assert len(response.content) == 3


async def test_a_paused_search_is_resent_with_the_searches_left(
    server: ScriptedLLMServer,
) -> None:
    """The API checks the paused blocks it gets back, and `max_uses` holds per
    HTTP request: lowered on each resend, it caps the whole call."""
    first = searched(stop_reason="pause_turn")
    server.reply(first)
    server.reply(searched(stop_reason="pause_turn", web_search_requests=1))
    server.reply(anthropic_message(anthropic_text("done")))

    response = await make_client(server).complete(request())

    bodies = server.bodies()
    assert [body["tools"][-1]["max_uses"] for body in bodies] == [3, 2, 1]
    assert bodies[1]["messages"][-1] == {
        "role": "assistant",
        "content": first["content"],
    }
    assert len(bodies[2]["messages"][-1]["content"]) == 4
    assert response.text == "done"
    assert response.usage.input_tokens == 3000
    assert response.usage.web_searches == 2


async def test_a_turn_still_paused_after_two_resends_fails(
    server: ScriptedLLMServer,
) -> None:
    """A turn that never finishes must not loop and bill forever, and its
    unanswered search would fail the next request of a conversation."""
    for _ in range(3):
        server.reply(searched(stop_reason="pause_turn"))

    with pytest.raises(LLMOutputError) as caught:
        await make_client(server).complete(request(web_search=WebSearch(max_uses=9)))

    assert len(server.requests) == 3
    assert caught.value.usage is not None
    assert caught.value.usage.input_tokens == 3000
    assert caught.value.usage.web_searches == 3


async def test_a_paused_turn_with_no_searches_left_fails_at_once(
    server: ScriptedLLMServer,
) -> None:
    server.reply(searched(stop_reason="pause_turn"))

    with pytest.raises(LLMOutputError):
        await make_client(server).complete(request(web_search=WebSearch(max_uses=1)))

    assert len(server.requests) == 1


async def test_a_pause_ending_in_text_is_resent_too(server: ScriptedLLMServer) -> None:
    """The stop reason, not the last block, says the turn is unfinished: the
    API resumes any paused answer sent back unchanged."""
    paused = anthropic_message(
        anthropic_text("Looking further."), stop_reason="pause_turn"
    )
    server.reply(paused)
    server.reply(anthropic_message(anthropic_text("done")))

    response = await make_client(server).complete(request())

    assert server.bodies()[1]["messages"][-1] == {
        "role": "assistant",
        "content": paused["content"],
    }
    assert response.text == "Looking further.done"


async def test_an_empty_pause_resends_the_request_as_it_was(
    server: ScriptedLLMServer,
) -> None:
    """An empty assistant turn is a 400; the request as it was resumes the
    turn the same way."""
    server.reply(anthropic_message(stop_reason="pause_turn"))
    server.reply(anthropic_message(anthropic_text("done")))

    response = await make_client(server).complete(request())

    first, second = server.bodies()
    assert second["messages"] == first["messages"]
    assert response.text == "done"


async def test_an_outage_on_a_resend_keeps_what_was_billed(
    server: ScriptedLLMServer,
) -> None:
    server.reply(searched(stop_reason="pause_turn"))
    server.reply({"type": "error", "error": {"type": "api_error"}}, status=500)

    with pytest.raises(LLMUnavailable) as caught:
        await make_client(server).complete(request())

    assert caught.value.usage is not None
    assert caught.value.usage.input_tokens == 1000
    assert caught.value.usage.web_searches == 1


async def test_a_refused_resend_adds_its_own_usage(
    server: ScriptedLLMServer,
) -> None:
    server.reply(searched(stop_reason="pause_turn"))
    server.reply(anthropic_message(stop_reason="refusal"))

    with pytest.raises(LLMRefused) as caught:
        await make_client(server).complete(request())

    assert caught.value.usage is not None
    assert caught.value.usage.input_tokens == 2000
    assert caught.value.usage.web_searches == 1


async def test_a_continued_turn_ends_with_the_last_answer(
    server: ScriptedLLMServer,
) -> None:
    server.reply(searched(stop_reason="pause_turn"))
    server.reply(anthropic_message(anthropic_text("done")))

    response = await make_client(server).complete(request())

    assert response.stop_reason == "end_turn"
    assert response.text == "done"
    assert response.usage.web_searches == 1


async def test_a_search_is_priced(server: ScriptedLLMServer) -> None:
    """Searches are billed apart from tokens, at $10 per 1000."""
    server.reply(searched(web_search_requests=2))

    response = await make_client(server).complete(request())

    # 1000 input tokens at $2/M, 200 output at $10/M, two searches at $0.01.
    assert response.usage.cost_usd == Decimal("0.024")
    assert response.usage.web_searches == 2


async def test_an_unpriced_model_keeps_an_unknown_cost(
    server: ScriptedLLMServer,
) -> None:
    """The search price alone would read as the whole cost of the call."""
    server.reply(searched(model="claude-unknown"))

    response = await make_client(server).complete(request(model="claude-unknown"))

    assert response.usage.cost_usd is None
    assert response.usage.web_searches == 1


async def test_a_request_timeout_reaches_the_call(server: ScriptedLLMServer) -> None:
    """A search may be slower than a plain answer; the caller bounds it to
    what is left of its own deadline instead of the configured timeout."""
    server.reply(anthropic_message(anthropic_text("ok")))

    await make_client(server).complete(request(timeout_seconds=0.5))

    assert server.requests[0].extensions["timeout"]["read"] == 0.5


async def test_structured_refuses_web_search(server: ScriptedLLMServer) -> None:
    """The API does not combine search results with a JSON output format."""

    class Answer(BaseModel):
        kcal: int

    with pytest.raises(ValueError, match="web_search"):
        await make_client(server).structured(request(), Answer)

    assert server.requests == []


SECRETS = ("oat milk", "example", "Barista", "Soy")


def _clean(records: list[logging.LogRecord]) -> bool:
    text = " ".join(
        f"{record.getMessage()} {record.args!r} {record.exc_info!r}"
        for record in records
    )
    return not any(secret in text for secret in SECRETS)


async def test_nothing_of_the_search_reaches_the_log(
    server: ScriptedLLMServer,
) -> None:
    server.reply(searched(anthropic_cited_text("4 g fat", *OAT)))

    with captured_logs("src.core.llm.reporting") as records:
        await make_client(server).complete(request())

    [record] = records
    assert "web_searches=1" in record.getMessage()
    assert _clean(records)


async def test_a_failed_search_call_logs_nothing_of_the_search(
    server: ScriptedLLMServer,
) -> None:
    server.reply(searched(stop_reason="pause_turn"))

    with captured_logs("src.core.llm.reporting") as records:
        with pytest.raises(LLMOutputError) as caught:
            await make_client(server).complete(
                request(web_search=WebSearch(max_uses=1))
            )

    assert records
    assert _clean(records)
    assert not any(secret in str(caught.value) for secret in SECRETS)
