import re

from aiogram import Bot, F, Router, html
from aiogram.enums import ChatType
from aiogram.filters import Command, CommandObject
from aiogram.types import Message
from dishka import FromDishka

from src.core.telegram.alerts import DeveloperAlerter
from src.core.telegram.role_menus import MenuReset, RoleMenuChats, reset_chat_menu
from src.core.telegram.roles import IsDeveloper, Roles
from src.developer.status import render_status
from src.main.config import AppConfig
from src.system.services import HealthService

# ASCII digits only: int() would also take "1_000" and other scripts' digits.
# At most 19 digits keeps int() cheap; the range check below does the rest.
CHAT_ID = re.compile(r"-?[0-9]{1,19}")
# A Telegram chat id is a nonzero signed 64-bit integer.
CHAT_ID_MAX = 2**63 - 1
RESET_MENU_USAGE = "Usage: /reset_menu CHAT_ID"


async def status(
    message: Message,
    health: FromDishka[HealthService],
    app_config: FromDishka[AppConfig],
) -> None:
    report = await health.get_report()
    await message.answer(render_status(report, app_config.PROJECT_NAME))


async def send_test_alert(
    message: Message,
    alerter: FromDishka[DeveloperAlerter],
    app_config: FromDishka[AppConfig],
) -> None:
    sender = message.from_user.id if message.from_user else "unknown"
    await alerter.send(
        f"Test alert from <b>{html.quote(app_config.PROJECT_NAME)}</b> "
        f"{html.quote(app_config.VERSION)} ({html.quote(app_config.COMMIT_SHA)}), "
        f"requested by {sender}"
    )
    await message.answer("Test alert sent. Not there? The bot log says why.")


async def reset_menu(
    message: Message,
    command: CommandObject,
    bot: Bot,
    menus: FromDishka[RoleMenuChats],
    roles: FromDishka[Roles],
) -> None:
    # The usage text never repeats the argument: it is whatever was typed.
    argument = (command.args or "").strip()
    chat_id = int(argument) if CHAT_ID.fullmatch(argument) else 0
    if not 0 < abs(chat_id) <= CHAT_ID_MAX:
        await message.answer(RESET_MENU_USAGE)
        return
    match await reset_chat_menu(bot, menus, roles, chat_id):
        case MenuReset.MEMBER:
            text = (
                f"Chat {chat_id} holds a role, so its menu stays: "
                "the next bot restart sets it again."
            )
        case MenuReset.REMOVED:
            text = f"Role menu of chat {chat_id} removed."
        case MenuReset.GONE:
            text = (
                f"Chat {chat_id} not found: it never opened the bot or does not "
                "exist; nothing to remove."
            )
        case MenuReset.BLOCKED_UNRECORDED:
            text = (
                f"Chat {chat_id} has blocked the bot, and the record could not "
                "be saved; run /reset_menu again after it unblocks."
            )
        case MenuReset.BLOCKED:
            text = (
                f"Chat {chat_id} has blocked the bot; "
                "the first bot restart after it unblocks removes its menu."
            )
        case MenuReset.RECORD_KEPT:
            text = (
                f"Role menu of chat {chat_id} removed. Redis is unavailable, "
                "so the chat stays on record until the next bot restart clears it."
            )
    await message.answer(text)


def build_developer_router() -> Router:
    """Developer commands, private chats only. A non-developer's command
    falls through to the routers below, so the bot does not reveal it exists."""
    router = Router(name="developer")
    router.message.filter(F.chat.type == ChatType.PRIVATE, IsDeveloper())
    router.callback_query.filter(F.message.chat.type == ChatType.PRIVATE, IsDeveloper())
    router.message.register(status, Command("status"))
    router.message.register(send_test_alert, Command("test_alert"))
    router.message.register(reset_menu, Command("reset_menu"))
    return router
