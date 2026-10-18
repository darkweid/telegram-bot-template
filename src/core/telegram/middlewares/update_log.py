"""One DEBUG line per update: its id, type, the handler that took it, how it
ended and how long it took.

`UpdateLogMiddleware` sits on `dp.update` and puts an `UpdateTrace` into the
middleware data; `HandlerNameMiddleware`, an inner middleware on every Telegram
observer, writes the chosen handler into it. aiogram hands each level a copy of
`data`, but the trace object inside it is shared, so the outer middleware sees
what the inner one wrote.

An update an inner middleware stops after a handler was chosen (throttling)
is logged as `outcome=ok` with that handler: the handler was chosen, the
middleware decided not to run it. An update an outer middleware stops before
any handler is chosen (a banned user) is `outcome=dropped`. A handler that
raises `SkipHandler` gives its place back: the trace names the handler that
took the update after it, or none. The line carries ids, names of our own
functions, the error class and milliseconds only, never anything the update
holds.
"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
import logging
from time import perf_counter
from typing import Any, Final

from aiogram import BaseMiddleware
from aiogram.dispatcher.event.bases import UNHANDLED, SkipHandler
from aiogram.types import TelegramObject, Update

from loggers import get_logger
from src.core.update_context import get_update_context

UPDATE_TRACE_KEY: Final = "update_trace"

logger = get_logger(__name__)


@dataclass(slots=True)
class UpdateTrace:
    handler: str | None = None


class UpdateLogMiddleware(BaseMiddleware):
    """Logs the update once it is handled, failed or left unhandled.

    Below DEBUG it adds nothing to the update, not even a clock read. An
    exception is logged by its class and re-raised unchanged, so the error
    handler answers as before. It must run inside `UpdateContextMiddleware`:
    the type comes from the bound context, which already turned a type newer
    than aiogram into "unknown".
    """

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        if not isinstance(event, Update) or not logger.isEnabledFor(logging.DEBUG):
            return await handler(event, data)
        trace = UpdateTrace()
        data[UPDATE_TRACE_KEY] = trace
        started = perf_counter()
        try:
            result = await handler(event, data)
        except BaseException as error:
            _log(event, trace, type(error).__name__, started)
            raise
        _log(event, trace, _outcome(trace, result), started)
        return result


def _outcome(trace: UpdateTrace, result: Any) -> str:
    if result is UNHANDLED:
        return "unhandled"
    return "dropped" if trace.handler is None else "ok"


def _log(update: Update, trace: UpdateTrace, outcome: str, started: float) -> None:
    context = get_update_context()
    logger.debug(
        "Update %s type=%s handler=%s outcome=%s ms=%d",
        update.update_id,
        context.update_type if context else "unknown",
        trace.handler or "-",
        outcome,
        (perf_counter() - started) * 1000,
    )


class HandlerNameMiddleware(BaseMiddleware):
    """Writes the chosen handler's name into the update's trace.

    The name is `__qualname__` of our own function: dishka's injection wrapper
    keeps it, so a handler is named by its module's function, not the wrapper.
    """

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        trace = data.get(UPDATE_TRACE_KEY)
        chosen = data.get("handler")
        if not isinstance(trace, UpdateTrace) or chosen is None:
            return await handler(event, data)
        previous = trace.handler
        callback = chosen.callback
        trace.handler = getattr(callback, "__qualname__", type(callback).__name__)
        try:
            return await handler(event, data)
        except SkipHandler:
            trace.handler = previous
            raise
