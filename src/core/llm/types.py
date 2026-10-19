from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from decimal import Decimal
import re
from typing import Final, Literal

from pydantic import BaseModel, JsonValue

from src.core.llm.enums import LLMProviderName, ModelTier

# The width of llm_usage.purpose.
PURPOSE_MAX_LENGTH = 64
# What both providers take as an image. Anthropic's 5 MB per-image limit
# applies to the base64 payload, which is 4/3 of the bytes, so the raw limit
# is three quarters of it.
IMAGE_MEDIA_TYPES = frozenset({"image/jpeg", "image/png", "image/gif", "image/webp"})
MAX_IMAGE_BYTES = 5 * 1024 * 1024 * 3 // 4
# The reasoning effort both providers take; the configuration sets one per
# tier.
type Effort = Literal["low", "medium", "high"]
# The narrower of the two APIs' rules for a tool name.
_TOOL_NAME = re.compile(r"[a-zA-Z0-9_-]{1,64}")

type LLMStop = Literal["end", "tool_use", "max_tokens"]
# Each search is billed apart from the tokens; the bound keeps one call's
# spend within reason whatever a caller asks for.
WEB_SEARCH_MAX_USES: Final = 10
# The name Anthropic's search tool goes out under; a caller's tool may not
# take it while a search is on.
WEB_SEARCH_TOOL_NAME: Final = "web_search"
# Anthropic's domain-list rules, the stricter of the two providers': an ASCII
# host name (an international one in its xn-- form) of letter-digit-hyphen
# labels that neither start nor end with a hyphen, no IP address, at most 64
# per list. Anything else is the caller's bug, refused before it is sent: the
# 400 it gets otherwise would read as an outage and switch to the fallback.
WEB_SEARCH_DOMAINS_MAX: Final = 64
_LABEL = r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
_DOMAIN = re.compile(rf"(?:{_LABEL}\.)+(?=[A-Za-z0-9-]*[A-Za-z]){_LABEL}")


@dataclass(frozen=True, slots=True)
class TextBlock:
    text: str


@dataclass(frozen=True, slots=True)
class ImageBlock:
    """Checked here: a provider answers a bad image with a 400, which reads as
    an outage and would switch to the fallback for a bug in the caller."""

    media_type: str
    data: bytes

    def __post_init__(self) -> None:
        if self.media_type not in IMAGE_MEDIA_TYPES:
            raise ValueError(
                f"image media type {self.media_type} is not one of "
                f"{sorted(IMAGE_MEDIA_TYPES)}"
            )
        if not self.data:
            raise ValueError("an image cannot be empty")
        if len(self.data) > MAX_IMAGE_BYTES:
            raise ValueError(f"an image may not exceed {MAX_IMAGE_BYTES} bytes")


@dataclass(frozen=True, slots=True)
class ToolUseBlock:
    """A call the model asked for. `input` is the model's JSON as it came:
    validating it against the tool's arguments is the caller's job, so that a
    bad call can go back to the model as an error instead of failing the run."""

    id: str
    name: str
    input: dict[str, JsonValue]


@dataclass(frozen=True, slots=True)
class ToolResultBlock:
    tool_use_id: str
    content: str
    is_error: bool = False


@dataclass(frozen=True, slots=True)
class ProviderBlock:
    """Part of an answer only its provider can read back: Anthropic's signed
    thinking, OpenRouter's reasoning_details. It goes back into the history
    unchanged; the other provider's adapter drops it."""

    provider: LLMProviderName
    data: JsonValue


type ContentBlock = (
    TextBlock | ImageBlock | ToolUseBlock | ToolResultBlock | ProviderBlock
)
type AnswerBlock = TextBlock | ToolUseBlock | ProviderBlock

_USER_ONLY = (ImageBlock, ToolResultBlock)
_ASSISTANT_ONLY = (ToolUseBlock, ProviderBlock)


@dataclass(frozen=True, slots=True)
class LLMMessage:
    """A string is sent as a string, so text-only requests keep their bodies;
    only a sequence is sent as blocks."""

    role: Literal["user", "assistant"]
    content: str | Sequence[ContentBlock]

    def __post_init__(self) -> None:
        if isinstance(self.content, str):
            return
        if not self.content:
            raise ValueError("a message needs at least one block")
        misplaced = _ASSISTANT_ONLY if self.role == "user" else _USER_ONLY
        for block in self.content:
            if isinstance(block, misplaced):
                raise ValueError(
                    f"{type(block).__name__} cannot be part of a {self.role} message"
                )


# How a log line or an error names a tool the request did not offer: the name
# a model wrote is model output and may echo user text.
UNKNOWN_TOOL_NAME: Final = "<unknown>"


@dataclass(frozen=True, slots=True)
class LLMTool:
    """A tool the model may call. Every field of `args` is required in the
    schema both APIs get (an optional one is `T | None` with no default), and
    length limits are field validators: strict schemas refuse maxLength."""

    name: str
    description: str
    args: type[BaseModel]

    def __post_init__(self) -> None:
        if not _TOOL_NAME.fullmatch(self.name):
            raise ValueError(f"tool name {self.name!r} must match {_TOOL_NAME.pattern}")


@dataclass(frozen=True, slots=True)
class WebSearch:
    """Searches the provider runs on its side during one call. `max_uses` is
    a cap, not a count: the model may search fewer times; OpenRouter's plugin
    ignores it and searches once per request. `allowed_domains` are bare
    ASCII host names such as `example.com` (`xn--` for an international one);
    empty means any site."""

    max_uses: int
    allowed_domains: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not 1 <= self.max_uses <= WEB_SEARCH_MAX_USES:
            raise ValueError(f"max_uses must be within 1..{WEB_SEARCH_MAX_USES}")
        if len(self.allowed_domains) > WEB_SEARCH_DOMAINS_MAX:
            raise ValueError(
                f"allowed_domains may name at most {WEB_SEARCH_DOMAINS_MAX} sites"
            )
        for domain in self.allowed_domains:
            if not _DOMAIN.fullmatch(domain):
                raise ValueError(f"allowed domain {domain!r} is not a host name")


@dataclass(frozen=True, slots=True)
class WebSource:
    """A page a search returned or the answer cited. Its URL and title are
    third-party text chosen by the model's query: user data for logging."""

    url: str
    title: str


def unique_sources(sources: Iterable[WebSource]) -> tuple[WebSource, ...]:
    """The first source of each URL, in the order given."""
    first: dict[str, WebSource] = {}
    for source in sources:
        first.setdefault(source.url, source)
    return tuple(first.values())


@dataclass(frozen=True, slots=True)
class LLMRequest:
    """One call to a model.

    `purpose` names the caller in llm_usage and in the call's log line: a
    domain constant such as NOTE_SUMMARY_PURPOSE, never text a user typed.
    `model` None takes the configured model of `tier` (MEDIUM by default); a
    model named here is the primary vendor's id and is dropped on a fallback.
    `temperature` None sends none; claude-sonnet-5-5 and claude-haiku-5-5
    reject any value but their default. `cache_system` asks the provider to
    cache the system prompt (and, on Anthropic, the history), which pays off
    only for a long prompt reused within minutes. `effort` None takes the
    configured effort of `tier`, and the model's own default when the tier has
    none; an effort named here replaces it. A model may answer with several
    tool calls at once. `web_search` asks the provider to search the web; the
    pages come back in `LLMResponse.sources`, and `structured()` refuses it.
    `timeout_seconds` replaces LLM_TIMEOUT_SECONDS for every attempt of this
    call, the fallback's included; it bounds one HTTP attempt, not the call,
    which retries, continued search turns and the fallback can each extend.
    """

    purpose: str
    messages: Sequence[LLMMessage]
    system: str | None = None
    model: str | None = None
    max_tokens: int = 1024
    temperature: float | None = None
    cache_system: bool = False
    tools: Sequence[LLMTool] = ()
    tool_choice: Literal["auto", "none"] = "auto"
    tier: ModelTier = ModelTier.MEDIUM
    effort: Effort | None = None
    web_search: WebSearch | None = None
    timeout_seconds: float | None = None

    def __post_init__(self) -> None:
        # Checked here rather than by the provider: a malformed request is a bug
        # in the caller and must not be reported, retried or failed over as an
        # outage.
        if not self.purpose:
            raise ValueError("purpose must name the caller")
        # A longer one would fit no llm_usage row, and the recorder's failed
        # write is only logged: the caller's whole spend would go missing.
        if len(self.purpose) > PURPOSE_MAX_LENGTH:
            raise ValueError(f"purpose is longer than {PURPOSE_MAX_LENGTH} characters")
        if not self.messages:
            raise ValueError("a request needs at least one message")
        if self.max_tokens < 1:
            raise ValueError("max_tokens must be positive")
        if self.timeout_seconds is not None and self.timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be positive")
        names = [tool.name for tool in self.tools]
        duplicates = sorted({name for name in names if names.count(name) > 1})
        if duplicates:
            raise ValueError(f"tools share a name: {', '.join(duplicates)}")
        if self.web_search is not None and WEB_SEARCH_TOOL_NAME in names:
            raise ValueError(f"the tool name {WEB_SEARCH_TOOL_NAME} is the search's")


@dataclass(frozen=True, slots=True)
class LLMUsage:
    """Token counts of one call and what they cost.

    `input_tokens` are the ones billed at the full input rate. Cache reads
    and cache writes are counted apart, as Anthropic reports them; an adapter
    for an API that folds cached tokens into the prompt count subtracts them.
    `cost_usd` is None when the model's price is unknown, and includes the
    price of `web_searches` when it is known.
    """

    input_tokens: int
    output_tokens: int
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    cost_usd: Decimal | None = None
    web_searches: int = 0

    def __post_init__(self) -> None:
        # The SDKs build responses without validating them, so a malformed body
        # can hand over a null count. Refused here, inside the adapter's guard
        # for such bodies, rather than in the log line or the llm_usage insert.
        counts = (
            self.input_tokens,
            self.output_tokens,
            self.cache_read_tokens,
            self.cache_write_tokens,
            self.web_searches,
        )
        if not all(isinstance(count, int) for count in counts):
            raise TypeError("token counts must be integers")


@dataclass(frozen=True, slots=True)
class LLMResponse:
    """`model` and `provider` name what actually answered, which after a
    fallback differs from what the request asked for. `stop` is the adapter's
    reading of the provider's reason, kept raw in `stop_reason`. `sources`
    lists the pages of the call's web searches, each URL once."""

    content: Sequence[AnswerBlock]
    usage: LLMUsage
    model: str
    provider: LLMProviderName
    stop: LLMStop
    stop_reason: str | None
    latency_ms: int
    sources: tuple[WebSource, ...] = ()

    @property
    def text(self) -> str:
        return "".join(
            block.text for block in self.content if isinstance(block, TextBlock)
        )

    @property
    def tool_calls(self) -> tuple[ToolUseBlock, ...]:
        return tuple(block for block in self.content if isinstance(block, ToolUseBlock))

    @property
    def assistant_turn(self) -> LLMMessage:
        """The answer as the next request's history needs it, provider blocks
        included. An empty answer becomes an empty string: a message of no
        blocks is refused."""
        if not self.content:
            return LLMMessage(role="assistant", content="")
        return LLMMessage(role="assistant", content=tuple(self.content))


@dataclass(frozen=True, slots=True)
class StructuredResponse[T: BaseModel]:
    """`output` is already validated against the requested model; `response`
    keeps the raw text, usage and provider of the call that produced it."""

    output: T
    response: LLMResponse
