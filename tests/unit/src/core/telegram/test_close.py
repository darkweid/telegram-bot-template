from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import (
    AnswerCallbackQuery,
    DeleteMessage,
    EditMessageReplyMarkup,
    SendMessage,
)
from aiogram.types import CallbackQuery, Chat, InaccessibleMessage, Update, User
from aiogram.utils.i18n import I18n

from src.core.telegram.close import CloseCallback, close_button
from src.main.config import Config
from tests.factories.updates import build_callback_update
from tests.helpers.dispatcher import RunningBot, running_bot
from tests.helpers.logs import captured_logs
from tests.helpers.user import UseCases

TOO_OLD_EN = "This message is too old to delete"
TOO_OLD_RU = "Старое сообщение, удалить не могу"


def _press(language_code: str = "en") -> Update:
    return build_callback_update(
        CloseCallback().pack(), user_id=42, language_code=language_code
    )


def _ids(update: Update) -> tuple[int, int]:
    callback = update.callback_query
    assert callback is not None and callback.message is not None
    return callback.message.chat.id, callback.message.message_id


def _bad_request(
    method: DeleteMessage | EditMessageReplyMarkup, text: str
) -> TelegramBadRequest:
    return TelegramBadRequest(method=method, message=f"Bad Request: {text}")


def _refuse_delete(running: RunningBot, update: Update, text: str) -> None:
    chat_id, message_id = _ids(update)
    running.session.queue(
        DeleteMessage,
        _bad_request(DeleteMessage(chat_id=chat_id, message_id=message_id), text),
    )


def _answer(running: RunningBot) -> AnswerCallbackQuery:
    [answer] = running.session.sent(AnswerCallbackQuery)
    return answer


def test_the_callback_packs_to_its_prefix_alone() -> None:
    """The button's payload is the whole wire format: one byte of the 64
    Telegram allows, and a prefix no other callback class may take."""
    assert CloseCallback().pack() == "x"


async def test_the_button_carries_the_close_callback(i18n: I18n) -> None:
    with i18n.context(), i18n.use_locale("ru"):
        button = close_button()
    assert button.text == "✖ Закрыть"
    assert button.callback_data == "x"


async def test_close_deletes_the_message(settings: Config, i18n: I18n) -> None:
    update = _press()
    async with running_bot(settings, i18n, UseCases()) as running:
        await running.feed(update)
        [delete] = running.session.sent(DeleteMessage)
        assert (delete.chat_id, delete.message_id) == _ids(update)
        assert running.session.sent(EditMessageReplyMarkup) == []
        assert _answer(running).text is None


async def test_a_too_old_message_loses_its_keyboard(
    settings: Config, i18n: I18n
) -> None:
    """Telegram keeps a bot's message older than 48 hours: the press still
    has to leave a visible result and say why the message stayed."""
    for language_code, expected in (("en", TOO_OLD_EN), ("ru", TOO_OLD_RU)):
        update = _press(language_code)
        async with running_bot(settings, i18n, UseCases()) as running:
            _refuse_delete(running, update, "message can't be deleted for everyone")
            await running.feed(update)
            [edit] = running.session.sent(EditMessageReplyMarkup)
            assert (edit.chat_id, edit.message_id) == _ids(update)
            assert edit.reply_markup is None
            assert _answer(running).text == expected


async def test_a_too_old_message_without_a_keyboard_still_answers(
    settings: Config, i18n: I18n
) -> None:
    """A second press on an old message finds its keyboard already gone:
    that is not a failure, and the person still hears why nothing changed."""
    update = _press()
    chat_id, message_id = _ids(update)
    async with running_bot(settings, i18n, UseCases()) as running:
        _refuse_delete(running, update, "message can't be deleted for everyone")
        running.session.queue(
            EditMessageReplyMarkup,
            _bad_request(
                EditMessageReplyMarkup(chat_id=chat_id, message_id=message_id),
                "message is not modified: specified new message content and "
                "reply markup are exactly the same",
            ),
        )
        with captured_logs("src.core.telegram.errors") as records:
            await running.feed(update)
        assert _answer(running).text == TOO_OLD_EN
        assert running.session.sent(SendMessage) == []
        assert records == []


async def test_a_message_already_gone_closes_silently(
    settings: Config, i18n: I18n
) -> None:
    """A double tap reaches a message the first tap deleted: the outcome the
    person wanted already holds, so nothing is reported."""
    update = _press()
    async with running_bot(settings, i18n, UseCases()) as running:
        _refuse_delete(running, update, "message to delete not found")
        with captured_logs("src.core.telegram.errors") as records:
            await running.feed(update)
        assert running.session.sent(EditMessageReplyMarkup) == []
        assert _answer(running).text is None
        assert running.session.sent(SendMessage) == []
        assert records == []


async def test_another_bad_request_is_not_swallowed(
    settings: Config, i18n: I18n
) -> None:
    """Only the refusals the handler understands are its own; anything else
    is a failure the errors router must log and report."""
    update = _press()
    async with running_bot(settings, i18n, UseCases()) as running:
        _refuse_delete(running, update, "chat not found")
        with captured_logs("src.core.telegram.errors") as records:
            await running.feed(update)
        assert running.session.sent(EditMessageReplyMarkup) == []
        assert [record.getMessage() for record in records] == [
            "Unhandled TelegramBadRequest"
        ]
        assert len(running.session.sent(SendMessage)) == 1


async def test_close_works_on_an_inaccessible_message(
    settings: Config, i18n: I18n
) -> None:
    """Telegram sends a press on a message older than its window as an
    InaccessibleMessage: it still carries the ids the delete needs."""
    callback = CallbackQuery(
        id="1",
        from_user=User(id=42, is_bot=False, first_name="Ann", language_code="en"),
        chat_instance="instance",
        message=InaccessibleMessage(chat=Chat(id=42, type="private"), message_id=7),
        data=CloseCallback().pack(),
    )
    async with running_bot(settings, i18n, UseCases()) as running:
        await running.feed(Update(update_id=999_101, callback_query=callback))
        [delete] = running.session.sent(DeleteMessage)
        assert (delete.chat_id, delete.message_id) == (42, 7)


async def test_close_without_a_message_is_not_handled(
    settings: Config, i18n: I18n
) -> None:
    """A press from an inline message has no chat message to delete; it
    falls through to the router that answers any foreign callback."""
    callback = CallbackQuery(
        id="1",
        from_user=User(id=42, is_bot=False, first_name="Ann", language_code="en"),
        chat_instance="instance",
        inline_message_id="inline-1",
        data=CloseCallback().pack(),
    )
    async with running_bot(settings, i18n, UseCases()) as running:
        await running.feed(Update(update_id=999_102, callback_query=callback))
        assert running.session.sent(DeleteMessage) == []
        assert len(running.session.sent(AnswerCallbackQuery)) == 1


async def test_an_unexpected_refusal_of_the_fallback_edit_is_not_swallowed(
    settings: Config, i18n: I18n
) -> None:
    """Only a keyboard already gone or a message already gone is a normal end
    of the fallback; any other refusal is a failure to report."""
    update = _press()
    chat_id, message_id = _ids(update)
    async with running_bot(settings, i18n, UseCases()) as running:
        _refuse_delete(running, update, "message can't be deleted for everyone")
        running.session.queue(
            EditMessageReplyMarkup,
            _bad_request(
                EditMessageReplyMarkup(chat_id=chat_id, message_id=message_id),
                "chat not found",
            ),
        )
        with captured_logs("src.core.telegram.errors") as records:
            await running.feed(update)
        assert [record.getMessage() for record in records] == [
            "Unhandled TelegramBadRequest"
        ]
        assert _answer(running).text != TOO_OLD_EN
