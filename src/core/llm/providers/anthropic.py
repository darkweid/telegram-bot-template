import base64
from collections.abc import Iterable, Mapping
import dataclasses
from decimal import Decimal
from functools import partial
import time
from types import MappingProxyType
from typing import Final, Literal, cast

import anthropic
from anthropic import (
    AsyncAnthropic,
    NotGiven,
    Omit,
    not_given,
    omit,
    transform_schema,
)
from anthropic.types import (
    AssistantMessageParam,
    Base64ImageSourceParam,
    CacheControlEphemeralParam,
    ContentBlock as AnthropicContentBlock,
    ContentBlockParam,
    ImageBlockParam,
    JSONOutputFormatParam,
    Message,
    MessageParam,
    OutputConfigParam,
    RedactedThinkingBlock as AnthropicRedactedThinkingBlock,
    ServerToolUseBlock as AnthropicServerToolUseBlock,
    TextBlock as AnthropicTextBlock,
    TextBlockParam,
    ThinkingBlock as AnthropicThinkingBlock,
    ToolChoiceAutoParam,
    ToolChoiceNoneParam,
    ToolChoiceParam,
    ToolParam,
    ToolResultBlockParam,
    ToolUnionParam,
    ToolUseBlock as AnthropicToolUseBlock,
    ToolUseBlockParam,
    UserMessageParam,
    WebSearchTool20260209Param,
    WebSearchToolResultBlock as AnthropicWebSearchToolResultBlock,
)
import httpx2
from pydantic import BaseModel, JsonValue

from src.core.llm.enums import LLMProviderName, ModelTier
from src.core.llm.errors import (
    LLMError,
    LLMOutputError,
    LLMRateLimited,
    LLMRefused,
    LLMTimeout,
    LLMUnavailable,
)
from src.core.llm.reporting import billed_usage, report_llm_call
from src.core.llm.structured import combine_usage, validated_with_repair
from src.core.llm.types import (
    UNKNOWN_TOOL_NAME,
    WEB_SEARCH_TOOL_NAME,
    AnswerBlock,
    ContentBlock,
    Effort,
    ImageBlock,
    LLMRequest,
    LLMResponse,
    LLMStop,
    LLMUsage,
    ProviderBlock,
    StructuredResponse,
    TextBlock,
    ToolResultBlock,
    ToolUseBlock,
    WebSource,
    unique_sources,
)
from src.core.llm.usage.pricing import COST_QUANTUM, PricingTable

ANTHROPIC_BASE_URL = "https://api.anthropic.com"

_PROVIDER = LLMProviderName.ANTHROPIC

WEB_SEARCH_TOOL: Final = "web_search_20260209"
# The list price, $10 per 1000 searches (checked 2026-10-19): the API
# reports the count, not its cost.
WEB_SEARCH_USD: Final = Decimal("0.01")
# A search turn the API pauses is resent this many times at most; one that
# still pauses is an LLMOutputError rather than billing on.
PAUSE_TURNS_MAX: Final = 2

# Must list what IMAGE_MEDIA_TYPES does (test_the_image_types_match_...).
type ImageMediaType = Literal["image/jpeg", "image/png", "image/gif", "image/webp"]

_STOPS: Mapping[str, LLMStop] = {
    "tool_use": "tool_use",
    "max_tokens": "max_tokens",
    "model_context_window_exceeded": "max_tokens",
}


def _stop(reason: str | None) -> LLMStop:
    # end_turn and stop_sequence; also pause_turn, which `_send` continues or
    # raises, so it is never the stop of a returned answer.
    return _STOPS.get(reason or "", "end")


class AnthropicLLMClient:
    """LLMClient over the Anthropic Messages API.

    Retries (408, 409, 429, 5xx, connection errors) and the per-attempt
    timeout are the SDK's own, set from LLM_MAX_RETRIES and
    LLM_TIMEOUT_SECONDS. The cost is computed from the response's usage with
    the price table: the API does not return one. `LLMRequest.timeout_seconds`
    bounds each attempt, not the call: retries and continuations each get it.

    The model is the request's own or the configured one of its tier, and the
    call is priced by that id. The effort is likewise the request's own or the
    one `efforts` holds for its tier; a tier missing there sends none.

    `structured` asks for JSON through `output_config.format`, not forced
    tool use: claude-sonnet-5-5 and claude-opus-5-5 reject `tool_choice`
    "tool" and "any" with a 400. `LLMRequest.temperature` is not sent: the current
    models reject sampling parameters and the SDK no longer accepts them.

    Tools go out with closed schemas but not strict: the API compiles all
    strict tools of a request into one grammar and answers 400 once it is too
    large, so the caller validates each call (the agent loop does). They carry
    `disable_parallel_tool_use`; `tool_choice` "any" and "tool" are not
    offered: the current models reject them, as noted for `structured`.
    Thinking is not requested: the current models think on their own, and
    their signed blocks come back as `ProviderBlock`s.

    `LLMRequest.web_search` adds the server-side search tool, callable by the
    model directly only. Its calls and results come back as `ProviderBlock`s
    (the API checks their encrypted content when they are sent back), the
    pages of successful results and of the answer's citations as `sources`,
    and their count prices at WEB_SEARCH_USD each. A turn the API pauses
    mid-search is resent up to PAUSE_TURNS_MAX times, with `max_uses` lowered
    by the searches already run, and returned as one answer with the usage of
    every part; one still paused after that is an LLMOutputError, since its
    unanswered search would fail the next request of a conversation. Search
    must be enabled for the organization in the Console: otherwise every
    such request is a 400. `structured` refuses a search.
    """

    def __init__(
        self,
        *,
        api_key: str,
        models: Mapping[ModelTier, str],
        efforts: Mapping[ModelTier, Effort] = MappingProxyType({}),
        pricing: PricingTable,
        timeout_seconds: float,
        max_retries: int,
        http_client: httpx2.AsyncClient | None = None,
    ) -> None:
        # base_url is explicit so ANTHROPIC_BASE_URL in the environment cannot
        # send the key somewhere else.
        self._client = AsyncAnthropic(
            api_key=api_key,
            base_url=ANTHROPIC_BASE_URL,
            timeout=timeout_seconds,
            max_retries=max_retries,
            http_client=http_client,
        )
        self._models = models
        self._efforts = efforts
        self._pricing = pricing

    async def aclose(self) -> None:
        await self._client.close()

    async def complete(self, request: LLMRequest) -> LLMResponse:
        model = request.model or self._models[request.tier]
        started = time.perf_counter()
        try:
            response = await self._send(request, model=model, output_format=None)
        except LLMError as error:
            self._report(request, model, started, None, error)
            raise
        self._report(request, model, started, response, None)
        return response

    async def structured[T: BaseModel](
        self, request: LLMRequest, output: type[T]
    ) -> StructuredResponse[T]:
        model = request.model or self._models[request.tier]
        # transform_schema makes the pydantic schema strict (no extra keys)
        # and drops constraints the API cannot enforce; pydantic still checks
        # them on the answer.
        output_format: JSONOutputFormatParam = {
            "type": "json_schema",
            "schema": transform_schema(output),
        }
        send = partial(self._send, model=model, output_format=output_format)
        started = time.perf_counter()
        try:
            result = await validated_with_repair(send, request, output, _PROVIDER)
        except LLMError as error:
            self._report(request, model, started, None, error)
            raise
        self._report(request, model, started, result.response, None)
        return result

    async def _send(
        self,
        request: LLMRequest,
        *,
        model: str,
        output_format: JSONOutputFormatParam | None,
    ) -> LLMResponse:
        response = await self._send_once(
            request, model=model, output_format=output_format
        )
        continuations = 0
        while response.stop_reason == "pause_turn":
            search = request.web_search
            # max_uses holds per HTTP request; lowered here, it holds for the
            # whole call.
            left = (
                0 if search is None else search.max_uses - response.usage.web_searches
            )
            if search is None or left < 1 or continuations == PAUSE_TURNS_MAX:
                raise LLMOutputError(
                    "search turn still paused", provider=_PROVIDER, usage=response.usage
                )
            continuations += 1
            # The paused answer goes back unchanged as the last assistant turn,
            # and the API carries on from it; an empty one cannot be sent, and
            # the request as it was resumes the same way.
            continued = dataclasses.replace(
                request,
                messages=(
                    [*request.messages, response.assistant_turn]
                    if response.content
                    else request.messages
                ),
                web_search=dataclasses.replace(search, max_uses=left),
            )
            try:
                part = await self._send_once(
                    continued, model=model, output_format=output_format
                )
            except LLMError as error:
                # The parts already answered were billed.
                error.usage = (
                    response.usage
                    if error.usage is None
                    else combine_usage(response.usage, error.usage)
                )
                raise
            response = dataclasses.replace(
                part,
                content=[*response.content, *part.content],
                usage=combine_usage(response.usage, part.usage),
                latency_ms=response.latency_ms + part.latency_ms,
                sources=unique_sources([*response.sources, *part.sources]),
            )
        return response

    async def _send_once(
        self,
        request: LLMRequest,
        *,
        model: str,
        output_format: JSONOutputFormatParam | None,
    ) -> LLMResponse:
        # Built before the try: a request the adapter cannot build is the
        # caller's bug, and read as an outage it would switch to the fallback.
        system = _system(request)
        messages = _messages(request)
        tools = _tools(request)
        tool_choice = _tool_choice(request)
        output_config = _output_config(
            request.effort or self._efforts.get(request.tier), output_format
        )
        # With the system breakpoint, a second one at the end of the history:
        # a tool loop resends all of it every step.
        cache_control: CacheControlEphemeralParam | Omit = (
            CacheControlEphemeralParam(type="ephemeral")
            if request.cache_system
            else omit
        )
        # not_given keeps the client's own timeout; omit is no value for the
        # transport and would break the request.
        timeout: float | NotGiven = (
            not_given if request.timeout_seconds is None else request.timeout_seconds
        )
        started = time.perf_counter()
        try:
            message = await self._client.messages.create(
                model=model,
                max_tokens=request.max_tokens,
                system=system,
                messages=messages,
                tools=tools,
                tool_choice=tool_choice,
                output_config=output_config,
                cache_control=cache_control,
                timeout=timeout,
            )
        except anthropic.APITimeoutError:
            raise LLMTimeout(
                "Anthropic request timed out", provider=_PROVIDER
            ) from None
        except anthropic.RateLimitError as error:
            raise LLMRateLimited(_describe(error), provider=_PROVIDER) from None
        except anthropic.AnthropicError as error:
            # Chained from None: an SDK error's message carries the response
            # body, which can echo the request.
            raise LLMUnavailable(_describe(error), provider=_PROVIDER) from None
        except ValueError:
            # A 200 whose body is cut or empty: the JSON decoder's error holds
            # the whole body, which can quote the answer, so nothing is kept.
            raise LLMUnavailable(
                "Anthropic returned an unreadable body", provider=_PROVIDER
            ) from None
        if not isinstance(message, Message):
            # The SDK hands back a non-JSON 200 body (an HTML error page from
            # a proxy) as a plain string.
            raise LLMUnavailable(
                "Anthropic returned a body that is not JSON", provider=_PROVIDER
            ) from None
        latency_ms = int((time.perf_counter() - started) * 1000)
        try:
            return self._response(
                message,
                model=model,
                structured=output_format is not None,
                latency_ms=latency_ms,
                tool_names=frozenset(tool.name for tool in request.tools),
            )
        except (AttributeError, TypeError):
            # The SDK builds the message without validating it, so a JSON body
            # that is no message (an error object, a null usage or content)
            # fails on first access to the missing field.
            raise LLMUnavailable(
                "Anthropic returned a body that is not a message", provider=_PROVIDER
            ) from None

    def _response(
        self,
        message: Message,
        *,
        model: str,
        structured: bool,
        latency_ms: int,
        tool_names: frozenset[str],
    ) -> LLMResponse:
        tokens = LLMUsage(
            input_tokens=message.usage.input_tokens,
            output_tokens=message.usage.output_tokens,
            cache_read_tokens=message.usage.cache_read_input_tokens or 0,
            cache_write_tokens=message.usage.cache_creation_input_tokens or 0,
            web_searches=(
                0
                if message.usage.server_tool_use is None
                else message.usage.server_tool_use.web_search_requests
            ),
        )
        # Priced by the requested id: the price table and the config use it.
        token_cost = self._pricing.cost(model, tokens)
        cost = (
            None
            if token_cost is None
            else (token_cost + tokens.web_searches * WEB_SEARCH_USD).quantize(
                COST_QUANTUM
            )
        )
        usage = dataclasses.replace(tokens, cost_usd=cost)
        if message.stop_reason == "refusal":
            category = (
                None if message.stop_details is None else message.stop_details.category
            )
            # A refusal is billed like any answer.
            raise LLMRefused(
                f"Anthropic refusal category={category}",
                provider=_PROVIDER,
                usage=usage,
            )
        stop = _stop(message.stop_reason)
        # Decided from the raw blocks, before they are parsed: the arguments
        # of a cut call may not even be an object.
        cut_calls = (
            [item for item in message.content if item.type == "tool_use"]
            if stop == "max_tokens"
            else []
        )
        if stop == "max_tokens" and (structured or cut_calls):
            # Truncated JSON fails validation again on a repair attempt that
            # has even less room left, and a cut tool call carries half its
            # arguments, so neither is attempted. The answer was billed.
            if cut_calls:
                name = _offered_name(getattr(cut_calls[0], "name", None), tool_names)
                detail = f"tool call cut at max_tokens: tool={name}"
            else:
                detail = "structured output cut at max_tokens"
            raise LLMOutputError(
                detail,
                provider=_PROVIDER,
                usage=usage,
            )
        try:
            content = [
                block
                for block in (_answer_block(item) for item in message.content)
                if block is not None
            ]
            sources = unique_sources(_found_pages(message.content))
        except (AttributeError, TypeError):
            # A tool call whose input is not an object, or a block the SDK
            # built without a field it needs: nothing in the answer can be
            # used, but it was billed.
            raise LLMUnavailable(
                "Anthropic returned a malformed content block",
                provider=_PROVIDER,
                usage=usage,
            ) from None
        return LLMResponse(
            content=content,
            usage=usage,
            model=message.model,
            provider=_PROVIDER,
            stop=stop,
            stop_reason=message.stop_reason,
            latency_ms=latency_ms,
            sources=sources,
        )

    def _report(
        self,
        request: LLMRequest,
        model: str,
        started: float,
        response: LLMResponse | None,
        error: LLMError | None,
    ) -> None:
        report_llm_call(
            provider=_PROVIDER,
            model=model if response is None else response.model,
            purpose=request.purpose,
            usage=billed_usage(None if response is None else response.usage, error),
            error=error,
            latency_ms=int((time.perf_counter() - started) * 1000),
        )


def _system(request: LLMRequest) -> str | list[TextBlockParam] | Omit:
    if request.system is None:
        return omit
    if not request.cache_system:
        return request.system
    # The breakpoint caches everything up to the end of the system prompt.
    # A prompt below the model's minimum cacheable length is sent uncached
    # without an error.
    return [
        TextBlockParam(
            type="text", text=request.system, cache_control={"type": "ephemeral"}
        )
    ]


def _describe(error: anthropic.AnthropicError) -> str:
    if isinstance(error, anthropic.APIStatusError):
        return (
            f"{type(error).__name__} status={error.status_code} "
            f"request_id={error.request_id}"
        )
    return type(error).__name__


def _messages(request: LLMRequest) -> list[MessageParam]:
    rendered: list[MessageParam] = []
    for message in request.messages:
        if isinstance(message.content, str):
            # An answer with no blocks is an empty string turn, and the API
            # refuses an empty assistant message that is not the last.
            if message.content or message.role == "user":
                rendered.append(_message(message.role, message.content))
            continue
        items = message.content
        if message.role == "user":
            # The API answers 400 to a user turn whose tool results do not
            # come first; the sort is stable, so each group keeps its order.
            items = sorted(
                items, key=lambda item: not isinstance(item, ToolResultBlock)
            )
        blocks = [
            block for block in (_block(item) for item in items) if block is not None
        ]
        # A turn of the other provider's reasoning or of empty text alone is
        # left with nothing, and the API refuses an empty one.
        if blocks:
            rendered.append(_message(message.role, blocks))
    return rendered


def _message(
    role: Literal["user", "assistant"], content: str | list[ContentBlockParam]
) -> MessageParam:
    # MessageParam is a union of one TypedDict per role, so the turn is built
    # from the role's own type.
    if role == "user":
        return UserMessageParam(role="user", content=content)
    return AssistantMessageParam(role="assistant", content=content)


def _block(block: ContentBlock) -> ContentBlockParam | None:
    match block:
        case TextBlock(text=text):
            # The API refuses an empty text block, and an answer can carry one
            # next to a tool call.
            return TextBlockParam(type="text", text=text) if text else None
        case ImageBlock(media_type=media_type, data=data):
            return ImageBlockParam(
                type="image",
                source=Base64ImageSourceParam(
                    type="base64",
                    media_type=cast(ImageMediaType, media_type),
                    data=base64.b64encode(data).decode("ascii"),
                ),
            )
        case ToolUseBlock(id=call_id, name=name, input=arguments):
            return ToolUseBlockParam(
                type="tool_use",
                id=call_id,
                name=name,
                # The param type is invariant in dict; the values are JSON.
                input=cast(dict[str, object], arguments),
            )
        case ToolResultBlock(tool_use_id=call_id, content=content, is_error=is_error):
            return ToolResultBlockParam(
                type="tool_result",
                tool_use_id=call_id,
                content=content,
                is_error=is_error,
            )
        case ProviderBlock(provider=provider, data=data):
            # Thinking is signed by the API and accepted back only unchanged;
            # the other provider's reasoning means nothing here.
            return cast(ContentBlockParam, data) if provider is _PROVIDER else None


def _answer_block(block: AnthropicContentBlock) -> AnswerBlock | None:
    match block:
        case AnthropicTextBlock():
            return TextBlock(block.text)
        case AnthropicToolUseBlock():
            if not isinstance(block.input, dict):
                # Caught in _response, which keeps the answer's usage.
                raise TypeError("tool_use input is not an object")
            return ToolUseBlock(
                id=block.id,
                name=block.name,
                input=cast(dict[str, JsonValue], block.input),
            )
        case (
            AnthropicThinkingBlock()
            | AnthropicRedactedThinkingBlock()
            | AnthropicServerToolUseBlock()
            | AnthropicWebSearchToolResultBlock()
        ):
            return ProviderBlock(
                provider=_PROVIDER,
                data=cast(JsonValue, block.model_dump(mode="json", exclude_none=True)),
            )
        case _:
            # Other server tools and kinds this client never asks for.
            return None


def _found_pages(blocks: Iterable[AnthropicContentBlock]) -> list[WebSource]:
    """The pages of successful search results, then those the text cites."""
    results: list[WebSource] = []
    cited: list[WebSource] = []
    for block in blocks:
        match block:
            case AnthropicWebSearchToolResultBlock(content=list() as pages):
                results.extend(
                    WebSource(url=page.url, title=page.title) for page in pages
                )
            case AnthropicTextBlock(citations=list() as citations):
                cited.extend(
                    WebSource(url=citation.url, title=citation.title or "")
                    for citation in citations
                    if citation.type == "web_search_result_location"
                )
    return [*results, *cited]


def _tools(request: LLMRequest) -> list[ToolUnionParam] | Omit:
    tools: list[ToolUnionParam] = [
        ToolParam(
            name=tool.name,
            description=tool.description,
            input_schema=transform_schema(tool.args),
        )
        for tool in request.tools
    ]
    if request.web_search is not None:
        search = WebSearchTool20260209Param(
            type=WEB_SEARCH_TOOL,
            name=WEB_SEARCH_TOOL_NAME,
            max_uses=request.web_search.max_uses,
            allowed_callers=["direct"],
        )
        if request.web_search.allowed_domains:
            search["allowed_domains"] = list(request.web_search.allowed_domains)
        tools.append(search)
    return tools or omit


def _tool_choice(request: LLMRequest) -> ToolChoiceParam | Omit:
    if not request.tools:
        return omit
    if request.tool_choice == "none":
        return ToolChoiceNoneParam(type="none")
    # "any" and "tool" are not offered: claude-sonnet-5-5 answers them with a
    # 400. One call per answer keeps the loop's steps one decision each.
    return ToolChoiceAutoParam(type="auto", disable_parallel_tool_use=True)


def _output_config(
    effort: Effort | None, output_format: JSONOutputFormatParam | None
) -> OutputConfigParam | Omit:
    config: OutputConfigParam = {}
    if effort is not None:
        config["effort"] = effort
    if output_format is not None:
        config["format"] = output_format
    return config or omit


def _offered_name(name: object, tool_names: frozenset[str]) -> str:
    """The name of a tool the request offered, or the placeholder: any other
    name is model output."""
    if isinstance(name, str) and name in tool_names:
        return name
    return UNKNOWN_TOOL_NAME
