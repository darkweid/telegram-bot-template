from collections.abc import Awaitable
from enum import StrEnum
from typing import cast

from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.types import BotCommandScopeChat
from redis.asyncio import Redis

from loggers import get_logger
from src.core.locales import SUPPORTED_LOCALES
from src.core.redis.errors import FAIL_OPEN_ERRORS
from src.core.telegram.roles import Roles

logger = get_logger(__name__)

ROLE_MENU_CHATS_KEY = "bot:role_menu_chats"


class MenuReset(StrEnum):
    MEMBER = "member"
    REMOVED = "removed"
    RECORD_KEPT = "record_kept"


class RoleMenuChats:
    """The chats the bot gave a role menu of their own.

    Telegram cannot list the chat scopes a bot has set, and `Roles` names only
    today's members, so without this record a chat that lost its role would
    keep the role's menu. Every method fails open on a Redis outage
    (`FAIL_OPEN_ERRORS`): one WARNING, and the caller goes on as if nothing
    were recorded. Any other `RedisError` is a bug and raises.
    """

    def __init__(self, redis: Redis) -> None:
        self._redis = redis

    async def known(self) -> set[int]:
        try:
            members = await cast(
                Awaitable[set[str]], self._redis.smembers(ROLE_MENU_CHATS_KEY)
            )
        except FAIL_OPEN_ERRORS as error:
            _warn_unavailable("read", error)
            return set()
        return {int(member) for member in members}

    async def add(self, chat_id: int) -> None:
        try:
            await self._redis.sadd(ROLE_MENU_CHATS_KEY, chat_id)
        except FAIL_OPEN_ERRORS as error:
            _warn_unavailable("add", error)

    async def discard(self, chat_id: int) -> bool:
        """False when Redis was unavailable and the record stays."""
        try:
            await self._redis.srem(ROLE_MENU_CHATS_KEY, chat_id)
        except FAIL_OPEN_ERRORS as error:
            _warn_unavailable("discard", error)
            return False
        return True


def _warn_unavailable(operation: str, error: Exception) -> None:
    logger.warning(
        "Role menu record unavailable operation=%s (%s)",
        operation,
        type(error).__name__,
    )


def is_chat_not_found(error: TelegramBadRequest) -> bool:
    """The one rejection that means the chat is out of reach (its owner never
    opened the bot); any other one is a bug in the request."""
    return "chat not found" in error.message.lower()


async def remove_chat_menu(bot: Bot, chat_id: int) -> None:
    """Delete the chat's own menu in every language the bot sets one in.

    A chat that blocked the bot or never opened it has no menu anyone can see,
    so Forbidden and "chat not found" end the call quietly; any other
    rejection raises, as it does when a menu is set.
    """
    scope = BotCommandScopeChat(chat_id=chat_id)
    try:
        for language_code in (None, *SUPPORTED_LOCALES):
            await bot.delete_my_commands(scope=scope, language_code=language_code)
    except TelegramForbiddenError:
        return
    except TelegramBadRequest as error:
        if not is_chat_not_found(error):
            raise


async def remove_former_member_menus(
    bot: Bot, menus: RoleMenuChats, roles: Roles
) -> None:
    """Remove the menu of every recorded chat that no longer holds a role.
    Runs before the role menus are set, so a current member is never touched."""
    for chat_id in sorted(await menus.known() - set(roles.members)):
        await remove_chat_menu(bot, chat_id)
        await menus.discard(chat_id)
        _log_removed(chat_id, "startup")


async def reset_chat_menu(
    bot: Bot, menus: RoleMenuChats, roles: Roles, chat_id: int
) -> MenuReset:
    """Remove a chat's role menu by hand, for menus set before they were
    recorded. A current member keeps theirs: removing it would leave them
    without a menu until the next start."""
    if roles.is_privileged(chat_id):
        return MenuReset.MEMBER
    await remove_chat_menu(bot, chat_id)
    forgotten = await menus.discard(chat_id)
    _log_removed(chat_id, "command")
    return MenuReset.REMOVED if forgotten else MenuReset.RECORD_KEPT


def _log_removed(chat_id: int, source: str) -> None:
    logger.info("Role menu removed chat_id=%s source=%s", chat_id, source)
