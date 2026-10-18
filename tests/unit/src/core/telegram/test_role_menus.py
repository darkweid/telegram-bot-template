from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.methods import DeleteMyCommands
from aiogram.types import BotCommandScopeChat
import pytest
import redis.exceptions as redis_exc

from src.core.locales import SUPPORTED_LOCALES
from src.core.telegram.role_menus import (
    ROLE_MENU_CHATS_KEY,
    MenuReset,
    RoleMenuChats,
    remove_former_member_menus,
    reset_chat_menu,
)
from src.core.telegram.roles import Roles
from tests.fakes.redis import InMemoryRedis
from tests.fakes.telegram import FakeTelegramSession, make_bot
from tests.helpers.logs import captured_logs

NOBODY = Roles(admins=frozenset(), developers=frozenset())
LOGGER = "src.core.telegram.role_menus"


def _deleted_for(session: FakeTelegramSession, chat_id: int) -> list[DeleteMyCommands]:
    return [
        call
        for call in session.sent(DeleteMyCommands)
        if isinstance(call.scope, BotCommandScopeChat) and call.scope.chat_id == chat_id
    ]


async def _recorded(*chat_ids: int) -> tuple[InMemoryRedis, RoleMenuChats]:
    redis = InMemoryRedis()
    menus = RoleMenuChats(redis)
    for chat_id in chat_ids:
        await menus.add(chat_id)
    return redis, menus


async def test_a_former_member_loses_the_menu_on_every_language() -> None:
    """The role menu was set once per language and the one without a language;
    a menu left in any of them keeps the role's commands in front of someone
    who no longer holds it."""
    session = FakeTelegramSession()
    _, menus = await _recorded(7)
    with captured_logs(LOGGER) as records:
        await remove_former_member_menus(make_bot(session), menus, NOBODY)
    assert [call.language_code for call in _deleted_for(session, 7)] == [
        None,
        *SUPPORTED_LOCALES,
    ]
    assert await menus.known() == set()
    assert [(r.levelname, r.getMessage()) for r in records] == [
        ("INFO", "Role menu removed chat_id=7 source=startup")
    ]


async def test_a_current_member_keeps_the_menu() -> None:
    """An admin who is still an admin must not lose the menu the same start
    sets again: a delete after the set would leave them with none."""
    session = FakeTelegramSession()
    _, menus = await _recorded(10)
    roles = Roles(admins=frozenset({10}), developers=frozenset())
    await remove_former_member_menus(make_bot(session), menus, roles)
    assert session.sent(DeleteMyCommands) == []
    assert await menus.known() == {10}


@pytest.mark.parametrize(
    "error",
    [
        TelegramForbiddenError(
            method=DeleteMyCommands(), message="Forbidden: bot was blocked by the user"
        ),
        TelegramBadRequest(
            method=DeleteMyCommands(), message="Bad Request: chat not found"
        ),
    ],
)
async def test_a_former_member_who_blocked_the_bot_is_forgotten(
    error: Exception,
) -> None:
    """A chat out of reach has no menu anyone sees; keeping its id would retry
    the delete on every start, and failing would keep the bot down."""
    session = FakeTelegramSession()
    session.queue(DeleteMyCommands, error)
    _, menus = await _recorded(7)
    await remove_former_member_menus(make_bot(session), menus, NOBODY)
    assert len(_deleted_for(session, 7)) == 1
    assert await menus.known() == set()


async def test_any_other_rejection_of_the_delete_fails() -> None:
    """Any other refusal is a bug in the request, as it is for a menu that is
    set; swallowing it would leave stale menus with nobody the wiser."""
    session = FakeTelegramSession()
    session.queue(
        DeleteMyCommands,
        TelegramBadRequest(method=DeleteMyCommands(), message="Bad Request: oops"),
    )
    _, menus = await _recorded(7)
    with pytest.raises(TelegramBadRequest):
        await remove_former_member_menus(make_bot(session), menus, NOBODY)
    assert await menus.known() == {7}


async def test_a_redis_outage_reads_as_nothing_recorded() -> None:
    """Redis passed the startup check, so a failure here is a blip: the menus
    still get set, and only the cleanup waits for the next start."""
    session = FakeTelegramSession()
    redis, menus = await _recorded(7)
    redis.fail_next_commands(1)
    with captured_logs(LOGGER) as records:
        await remove_former_member_menus(make_bot(session), menus, NOBODY)
    assert session.sent(DeleteMyCommands) == []
    assert [(r.levelname, r.args) for r in records] == [
        ("WARNING", ("read", "ConnectionError"))
    ]
    assert await menus.known() == {7}


async def test_a_redis_bug_is_not_swallowed() -> None:
    """Only an outage fails open; any other RedisError is a programming error
    that must surface instead of passing for an empty record."""
    redis, menus = await _recorded()
    redis.fail_next_commands(1, error=redis_exc.ResponseError("WRONGTYPE"))
    with pytest.raises(redis_exc.ResponseError):
        await menus.known()


async def test_ids_are_stored_as_one_set_under_the_documented_key() -> None:
    """The key is named in the guides for whoever inspects or clears it by
    hand."""
    redis, _ = await _recorded(10, 20)
    assert await redis.smembers(ROLE_MENU_CHATS_KEY) == {"10", "20"}


async def test_reset_chat_menu_keeps_a_member() -> None:
    """A member's menu removed by hand would stay gone until the next start,
    which is the one that sets it again."""
    session = FakeTelegramSession()
    _, menus = await _recorded(10)
    roles = Roles(admins=frozenset(), developers=frozenset({10}))
    outcome = await reset_chat_menu(make_bot(session), menus, roles, 10)
    assert outcome is MenuReset.MEMBER
    assert session.sent(DeleteMyCommands) == []
    assert await menus.known() == {10}


async def test_reset_chat_menu_removes_a_former_member() -> None:
    """Menus set before the record existed are invisible to the startup
    cleanup; the command is the way to remove them."""
    session = FakeTelegramSession()
    _, menus = await _recorded(7)
    with captured_logs(LOGGER) as records:
        outcome = await reset_chat_menu(make_bot(session), menus, NOBODY, 7)
    assert outcome is MenuReset.REMOVED
    assert len(_deleted_for(session, 7)) == 1 + len(SUPPORTED_LOCALES)
    assert await menus.known() == set()
    assert [r.getMessage() for r in records] == [
        "Role menu removed chat_id=7 source=command"
    ]


async def test_reset_chat_menu_reports_a_record_it_could_not_drop() -> None:
    """The menu is gone either way; the developer is told the record stays,
    and the next start removes the menu once more, which is harmless."""
    session = FakeTelegramSession()
    redis, menus = await _recorded(7)
    redis.fail_next_commands(1, error=redis_exc.OutOfMemoryError("OOM"))
    outcome = await reset_chat_menu(make_bot(session), menus, NOBODY, 7)
    assert outcome is MenuReset.RECORD_KEPT
    assert len(_deleted_for(session, 7)) == 1 + len(SUPPORTED_LOCALES)
    assert await menus.known() == {7}
