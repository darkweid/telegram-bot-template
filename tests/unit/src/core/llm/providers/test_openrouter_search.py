from typing import Any

from pydantic import BaseModel
import pytest

from src.core.llm.agent import ToolResult, run_agent
from src.core.llm.enums import LLMProviderName, ModelTier
from src.core.llm.errors import LLMRefused
from src.core.llm.providers.openrouter import OpenRouterLLMClient
from src.core.llm.types import (
    LLMMessage,
    LLMRequest,
    ProviderBlock,
    TextBlock,
    WebSearch,
    WebSource,
)
from tests.helpers.llm_bodies import (
    OPENROUTER_USAGE,
    anthropic_search_result,
    anthropic_server_tool_use,
    openrouter_completion,
    openrouter_tool_call,
)
from tests.helpers.llm_server import ScriptedLLMServer

MODELS = {ModelTier.MEDIUM: "anthropic/claude-sonnet-5.5"}
ASK = LLMMessage(role="user", content="oat milk barista")
OAT = ("https://www.example.com/oat-barista", "Oat Barista 1.5%")
SOY = ("https://shop.example.org/soy", "Soy drink")
PLUGIN = {"id": "web", "engine": "exa", "max_results": 5}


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


def make_client(server: ScriptedLLMServer) -> OpenRouterLLMClient:
    return OpenRouterLLMClient(
        api_key="sk-or-not-real",
        models=MODELS,
        app_url="",
        app_title="",
        timeout_seconds=7.0,
        max_retries=0,
        http_client=server.http_client(),
    )


async def test_the_web_plugin_goes_out_with_the_request(
    server: ScriptedLLMServer,
) -> None:
    """The engine is named: left out, OpenRouter runs a vendor's native search,
    which searches as often as the model likes and ignores the result cap."""
    server.reply(openrouter_completion())

    await make_client(server).complete(request())

    assert server.bodies()[0]["plugins"] == [PLUGIN]


async def test_allowed_domains_become_included_domains(
    server: ScriptedLLMServer,
) -> None:
    server.reply(openrouter_completion())

    await make_client(server).complete(
        request(web_search=WebSearch(max_uses=1, allowed_domains=("example.com",)))
    )

    [plugin] = server.bodies()[0]["plugins"]
    assert plugin["include_domains"] == ["example.com"]


async def test_a_request_without_search_sends_no_plugin(
    server: ScriptedLLMServer,
) -> None:
    server.reply(openrouter_completion())

    await make_client(server).complete(request(web_search=None))

    assert "plugins" not in server.bodies()[0]


async def test_url_citations_become_sources(server: ScriptedLLMServer) -> None:
    """A caller checks a page the model names against what was found."""
    server.reply(openrouter_completion("4 g fat", annotations=[OAT, SOY, OAT]))

    response = await make_client(server).complete(request())

    assert response.sources == (WebSource(*OAT), WebSource(*SOY))
    assert response.usage.web_searches == 1


async def test_a_reported_search_count_wins(server: ScriptedLLMServer) -> None:
    usage = {**OPENROUTER_USAGE, "server_tool_use": {"web_search_requests": 2}}
    server.reply(openrouter_completion(usage=usage))

    response = await make_client(server).complete(request())

    assert response.usage.web_searches == 2


async def test_an_unreadable_search_count_is_the_plugins_one(
    server: ScriptedLLMServer,
) -> None:
    usage = {**OPENROUTER_USAGE, "server_tool_use": {"web_search_requests": None}}
    server.reply(openrouter_completion(usage=usage))

    response = await make_client(server).complete(request())

    assert response.usage.web_searches == 1


@pytest.mark.parametrize(
    "answer",
    [{"refusal": "No."}, {"finish_reason": "content_filter"}],
    ids=["refusal", "content_filter"],
)
async def test_a_refused_search_still_counts_its_search(
    server: ScriptedLLMServer, answer: dict[str, Any]
) -> None:
    """The plugin runs whenever it is on, so a refusal was billed for it."""
    server.reply(openrouter_completion(**answer))

    with pytest.raises(LLMRefused) as caught:
        await make_client(server).complete(request())

    assert caught.value.usage is not None
    assert caught.value.usage.web_searches == 1


async def test_a_plain_request_counts_no_search(server: ScriptedLLMServer) -> None:
    server.reply(openrouter_completion())

    response = await make_client(server).complete(request(web_search=None))

    assert response.usage.web_searches == 0


async def test_anthropic_search_blocks_are_dropped(
    server: ScriptedLLMServer,
) -> None:
    """A fallback mid-loop carries Anthropic's server blocks, which mean
    nothing here; the search itself still goes out as the plugin."""
    server.reply(openrouter_completion())
    answered = LLMMessage(
        role="assistant",
        content=(
            ProviderBlock(LLMProviderName.ANTHROPIC, anthropic_server_tool_use("oat")),
            ProviderBlock(LLMProviderName.ANTHROPIC, anthropic_search_result([OAT])),
            TextBlock("Found it."),
        ),
    )

    await make_client(server).complete(
        request(messages=[ASK, answered, LLMMessage(role="user", content="more")])
    )

    body = server.bodies()[0]
    assert "encrypted_content" not in str(body["messages"])
    assert "server_tool_use" not in str(body["messages"])
    assert body["plugins"] == [PLUGIN]


async def test_structured_refuses_web_search(server: ScriptedLLMServer) -> None:
    class Answer(BaseModel):
        kcal: int

    with pytest.raises(ValueError, match="web_search"):
        await make_client(server).structured(request(), Answer)

    assert server.requests == []


async def test_a_request_timeout_reaches_the_call(server: ScriptedLLMServer) -> None:
    server.reply(openrouter_completion())

    await make_client(server).complete(request(timeout_seconds=0.5))

    assert server.requests[0].extensions["timeout"]["read"] == 0.5


async def test_a_malformed_citation_is_skipped(server: ScriptedLLMServer) -> None:
    """The SDK does not validate annotations; one bad citation must not cost
    the billed answer around it."""
    body = openrouter_completion("4 g fat", annotations=[OAT])
    body["choices"][0]["message"]["annotations"] = [
        {"type": "url_citation", "url_citation": None},
        {"type": "url_citation", "url_citation": {"title": "no url"}},
        {"type": "url_citation", "url_citation": {"url": SOY[0], "title": None}},
        {"type": "file", "file": {"name": "label.pdf"}},
        *body["choices"][0]["message"]["annotations"],
    ]
    server.reply(body)

    response = await make_client(server).complete(request())

    assert response.sources == (WebSource(SOY[0], ""), WebSource(*OAT))
    assert response.text == "4 g fat"


class LookupArgs(BaseModel):
    query: str


class Lookup:
    name = "lookup"
    description = "Finds a product in the base."
    args = LookupArgs

    async def run(self, args: LookupArgs) -> ToolResult:
        return ToolResult(content=f"no {args.query}")


async def test_the_plugin_searches_on_every_agent_step(
    server: ScriptedLLMServer,
) -> None:
    """The plugin knows no turn of its own: a fallback agent loop pays for a
    search on each step, which `web_searches` must show."""
    server.reply(
        openrouter_completion(
            None,
            tool_calls=[openrouter_tool_call("lookup", {"query": "oat"})],
            finish_reason="tool_calls",
            annotations=[OAT],
        )
    )
    server.reply(openrouter_completion("4 g fat", annotations=[OAT, SOY]))

    run = await run_agent(
        make_client(server), request(), [Lookup()], max_steps=3, deadline_seconds=5.0
    )

    assert [body["plugins"] for body in server.bodies()] == [[PLUGIN], [PLUGIN]]
    assert run.usage.web_searches == 2
    assert run.sources == (WebSource(*OAT), WebSource(*SOY))
