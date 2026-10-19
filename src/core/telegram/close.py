"""A "✖ Close" button any screen can carry: a press deletes its own message."""

from typing import Final

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters.callback_data import CallbackData
from aiogram.types import (
    CallbackQuery,
    InaccessibleMessage,
    InlineKeyboardButton,
    Message,
)
from aiogram.utils.callback_answer import CallbackAnswer
from aiogram.utils.i18n import gettext as _

# Telegram's refusals, matched as lowercase substrings of the error text.
_GONE: Final = "message to delete not found"
_TOO_OLD: Final = "message can't be deleted"
_NOTHING_TO_EDIT: Final = ("message is not modified", "message to edit not found")


class CloseCallback(CallbackData, prefix="x"):
    pass


def close_button() -> InlineKeyboardButton:
    """Needs an active locale, like every button built inside a request."""
    return InlineKeyboardButton(text=_("✖ Close"), callback_data=CloseCallback().pack())


async def close_message(
    callback: CallbackQuery,
    closed: Message | InaccessibleMessage,
    bot: Bot,
    callback_answer: CallbackAnswer,
) -> None:
    """`closed` is the press's message; only its ids are read, which an
    InaccessibleMessage (a message past Telegram's window) carries too."""
    chat_id, message_id = closed.chat.id, closed.message_id
    try:
        await bot.delete_message(chat_id, message_id)
    except TelegramBadRequest as error:
        text = error.message.lower()
        if _GONE in text:
            # A double tap: the first press already closed it.
            return
        if _TOO_OLD not in text:
            raise
        # Telegram refuses to delete a bot's message older than 48 hours in a
        # private chat: dropping the keyboard is the closest thing, and the
        # answer says why the message stayed.
        try:
            await bot.edit_message_reply_markup(
                chat_id=chat_id, message_id=message_id, reply_markup=None
            )
        except TelegramBadRequest as edit_error:
            edit_text = edit_error.message.lower()
            if not any(reason in edit_text for reason in _NOTHING_TO_EDIT):
                raise
        callback_answer.text = _("This message is too old to delete")


def build_close_router() -> Router:
    """A new router per dispatcher: aiogram attaches a router to one parent
    only. No chat or role filter: a press acts only on the message that
    carries the button."""
    router = Router(name="close")
    # A press from an inline message has no chat message: the filter leaves it
    # to the router that answers any foreign callback.
    router.callback_query.register(
        close_message, CloseCallback.filter(), F.message.as_("closed")
    )
    return router
