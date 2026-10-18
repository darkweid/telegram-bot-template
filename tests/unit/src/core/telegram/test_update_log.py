import logging

from aiogram import Router
from aiogram.methods import SendMessage
from aiogram.types import Message, Update
from aiogram.utils.i18n import I18n
import pytest

from src.core.telegram.middlewares import update_log
from src.main.config import Config
from src.user.callbacks import LanguageCallback
from src.user.handlers import choose_language, help_
from tests.factories.updates import (
    build_callback_update,
    build_message_update,
    build_my_chat_member_update,
)
from tests.helpers.dispatcher import running_bot
from tests.helpers.logs import captured_logs
from tests.helpers.user import UseCases

LOGGER = "src.core.telegram.middlewares.update_log"
SECRET = "SECRET-ARG-7731"


def _texts(records: list[logging.LogRecord]) -> list[str]:
    return [record.getMessage() for record in records]


async def test_a_handled_message_logs_its_handler_and_outcome(
    settings: Config, i18n: I18n
) -> None:
    """The handler's name is what tells a developer where an update went:
    the dishka wrapper must not hide it, and the text must stay out."""
    async with running_bot(settings, i18n, UseCases()) as running:
        with captured_logs(LOGGER) as records:
            await running.feed(build_message_update(f"/help {SECRET}", update_id=501))

    [record] = records
    assert record.levelno == logging.DEBUG
    message = record.getMessage()
    assert message.startswith(
        f"Update 501 type=message handler={help_.__qualname__} outcome=ok ms="
    )
    assert SECRET not in message
    assert all(SECRET not in str(arg) for arg in record.args or ())


async def test_a_failing_handler_logs_the_error_class_and_still_raises(
    settings: Config, i18n: I18n
) -> None:
    """A failure must leave its class in the trace while the error handler
    still answers the user as before; the error's text may quote input."""
    probe = Router(name="probe")

    async def explode(message: Message) -> None:
        raise RuntimeError(SECRET)

    probe.message.register(explode)
    async with running_bot(settings, i18n, UseCases()) as running:
        running.dp.include_router(probe)
        # First, ahead of every catch-all router a bot may add.
        running.dp.sub_routers.insert(0, running.dp.sub_routers.pop())
        with captured_logs(LOGGER) as records:
            await running.feed(build_message_update("hi", update_id=502))
        replies = running.session.sent(SendMessage)

    [record] = records
    message = record.getMessage()
    assert "handler=" + explode.__qualname__ in message
    assert "outcome=RuntimeError" in message
    assert SECRET not in message
    assert all(SECRET not in str(arg) for arg in record.args or ())
    [reply] = replies
    assert reply.text == "Something went wrong. Please try again later."


async def test_an_update_no_router_takes_is_unhandled(
    settings: Config, i18n: I18n
) -> None:
    """Only aiogram's own UNHANDLED marks an update nobody took, so a group's
    membership change is told apart from a handler that returned nothing."""
    async with running_bot(settings, i18n, UseCases()) as running:
        with captured_logs(LOGGER) as records:
            await running.feed(
                build_my_chat_member_update("kicked", chat_type="group", update_id=503)
            )

    [message] = _texts(records)
    assert "type=my_chat_member handler=- outcome=unhandled" in message


async def test_an_unknown_update_type_is_logged(settings: Config, i18n: I18n) -> None:
    """A type newer than aiogram must still leave its line, typed from the
    bound context, instead of failing on `event_type`."""
    async with running_bot(settings, i18n, UseCases()) as running:
        with captured_logs(LOGGER) as records, pytest.warns(RuntimeWarning):
            await running.feed(Update(update_id=504))

    [message] = _texts(records)
    assert message.startswith("Update 504 type=unknown handler=- outcome=unhandled")


async def test_a_callback_logs_its_handler(settings: Config, i18n: I18n) -> None:
    """Button presses go through other observers than messages; each must
    name its handler too."""
    data = LanguageCallback(code="en").pack()
    async with running_bot(settings, i18n, UseCases()) as running:
        with captured_logs(LOGGER) as records:
            await running.feed(build_callback_update(data, update_id=505))

    [message] = _texts(records)
    assert f"type=callback_query handler={choose_language.__qualname__}" in message


async def test_no_timing_is_taken_below_debug(
    settings: Config, i18n: I18n, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Production runs at INFO: the update line must cost nothing there."""
    calls: list[None] = []

    def counting() -> float:
        calls.append(None)
        return 0.0

    monkeypatch.setattr(update_log, "perf_counter", counting)
    logger = logging.getLogger(LOGGER)
    async with running_bot(settings, i18n, UseCases()) as running:
        with captured_logs(LOGGER) as records:
            logger.setLevel(logging.INFO)
            await running.feed(build_message_update("/help", update_id=506))

    assert calls == []
    assert records == []
