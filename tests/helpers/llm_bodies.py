"""Raw response bodies of both LLM APIs for ScriptedLLMServer: what the
provider sends, before any adapter reads it."""

from collections.abc import Sequence
import json

from pydantic import JsonValue

type JsonObject = dict[str, JsonValue]

ANTHROPIC_USAGE: JsonObject = {
    "input_tokens": 1000,
    "output_tokens": 200,
    "cache_read_input_tokens": 0,
    "cache_creation_input_tokens": 0,
}
OPENROUTER_USAGE: JsonObject = {
    "prompt_tokens": 120,
    "completion_tokens": 30,
    "total_tokens": 150,
    "cost": 0.000123,
}


def anthropic_text(text: str) -> JsonObject:
    return {"type": "text", "text": text}


def anthropic_tool_use(
    name: str, input: JsonObject, *, id: str = "toolu_1"
) -> JsonObject:
    return {"type": "tool_use", "id": id, "name": name, "input": input}


def anthropic_thinking(
    thinking: str = "Weighing the options.", *, signature: str = "sig-1"
) -> JsonObject:
    return {"type": "thinking", "thinking": thinking, "signature": signature}


def anthropic_server_tool_use(query: str, call_id: str = "srvtoolu_1") -> JsonObject:
    return {
        "type": "server_tool_use",
        "id": call_id,
        "name": "web_search",
        "input": {"query": query},
        "caller": {"type": "direct"},
    }


def anthropic_search_result(
    results: Sequence[tuple[str, str]], call_id: str = "srvtoolu_1"
) -> JsonObject:
    """`results` are (url, title) pairs."""
    pages: list[JsonValue] = [
        {
            "type": "web_search_result",
            "url": url,
            "title": title,
            "encrypted_content": f"enc-{index}",
            "page_age": "2 days ago",
        }
        for index, (url, title) in enumerate(results)
    ]
    return {
        "type": "web_search_tool_result",
        "tool_use_id": call_id,
        "content": pages,
        "caller": {"type": "direct"},
    }


def anthropic_search_error(code: str, call_id: str = "srvtoolu_1") -> JsonObject:
    return {
        "type": "web_search_tool_result",
        "tool_use_id": call_id,
        "content": {"type": "web_search_tool_result_error", "error_code": code},
    }


def anthropic_cited_text(text: str, url: str, title: str) -> JsonObject:
    return {
        "type": "text",
        "text": text,
        "citations": [
            {
                "type": "web_search_result_location",
                "cited_text": text,
                "encrypted_index": "idx-1",
                "title": title,
                "url": url,
            }
        ],
    }


def anthropic_message(
    *content: JsonObject,
    stop_reason: str = "end_turn",
    model: str = "claude-sonnet-5-5",
    usage: JsonObject | None = None,
    web_search_requests: int = 0,
) -> JsonObject:
    blocks: list[JsonValue] = [*content]
    billed: JsonObject = dict(usage or ANTHROPIC_USAGE)
    if web_search_requests:
        billed["server_tool_use"] = {"web_search_requests": web_search_requests}
    return {
        "id": "msg_1",
        "type": "message",
        "role": "assistant",
        "model": model,
        "content": blocks,
        "stop_reason": stop_reason,
        "stop_sequence": None,
        "stop_details": None,
        "usage": billed,
    }


def openrouter_tool_call(
    name: str, arguments: JsonObject | str, *, id: str = "call_1"
) -> JsonObject:
    """A string `arguments` goes out as it is, for a malformed call."""
    return {
        "id": id,
        "type": "function",
        "function": {
            "name": name,
            "arguments": (
                arguments if isinstance(arguments, str) else json.dumps(arguments)
            ),
        },
    }


def openrouter_completion(
    content: str | None = "Hello",
    *,
    tool_calls: list[JsonValue] | None = None,
    reasoning_details: list[JsonValue] | None = None,
    finish_reason: str = "stop",
    refusal: str | None = None,
    model: str = "anthropic/claude-sonnet-5.5",
    usage: JsonObject | None = None,
    annotations: Sequence[tuple[str, str]] = (),
) -> JsonObject:
    """`annotations` are (url, title) pairs of a web search's citations."""
    message: JsonObject = {"role": "assistant", "content": content, "refusal": refusal}
    if annotations:
        message["annotations"] = [
            {
                "type": "url_citation",
                "url_citation": {
                    "url": url,
                    "title": title,
                    "content": "",
                    "start_index": 0,
                    "end_index": 0,
                },
            }
            for url, title in annotations
        ]
    if tool_calls is not None:
        message["tool_calls"] = tool_calls
    if reasoning_details is not None:
        message["reasoning_details"] = reasoning_details
    return {
        "id": "gen-1",
        "object": "chat.completion",
        "created": 0,
        "model": model,
        "choices": [{"index": 0, "finish_reason": finish_reason, "message": message}],
        "usage": usage or OPENROUTER_USAGE,
    }
