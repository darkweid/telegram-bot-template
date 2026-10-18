from unittest.mock import AsyncMock

from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.methods import DeleteMyCommands
from aiogram.types import BotCommandScopeChat
import pytest
import redis.exceptions as redis_exc

from src.core.locales import SUPPORTED_LOCALES
from src.core.telegram.role_menus import (
    MenuReset,
    RoleMenuChats,
    remove_former_member_menus,
    reset_chat_menu,
    role_menu_chats_key,
)
from src.core.telegram.roles import Roles
from tests.fakes.redis import InMemoryRedis
from tests.fakes.telegram import FakeTelegramSession, make_bot
from tests.helpers.logs import captured_logs

NOBODY = Roles(admins=frozenset(), developers=frozenset())
LOGGER = "src.core.telegram.role_menus"
BOT_ID = 123456789
CHAT_NOT_FOUND = TelegramBadRequest(
    method=DeleteMyCommands(), message="Bad Request: chat not found"
)


def _deleted_for(session: FakeTelegramSession, chat_id: int) -> list[DeleteMyCommands]:
    return [
        call
        for call in session.sent(DeleteMyCommands)
        if isinstance(call.scope, BotCommandScopeChat) and call.scope.chat_id == chat_id
    ]


async def _recorded(*chat_ids: int) -> tuple[InMemoryRedis, RoleMenuChats]:
    redis = InMemoryRedis()
    menus = RoleMenuChats(redis, bot_id=BOT_ID)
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
        ("INFO", "Role menu removed chat_id=7 source=startup reached=True")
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
        CHAT_NOT_FOUND,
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
    with captured_logs(LOGGER) as records:
        await remove_former_member_menus(make_bot(session), menus, NOBODY)
    assert len(_deleted_for(session, 7)) == 1
    assert await menus.known() == set()
    assert [r.getMessage() for r in records] == [
        "Role menu removed chat_id=7 source=startup reached=False"
    ]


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


async def test_a_failed_discard_at_startup_keeps_the_id_and_goes_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The menu is already gone in Telegram; a lost SREM only means the next
    start deletes it once more, which must not cost this start."""
    session = FakeTelegramSession()
    redis, menus = await _recorded(7)
    # SMEMBERS answers; only the SREM after the delete hits the outage.
    monkeypatch.setattr(
        redis, "srem", AsyncMock(side_effect=redis_exc.ConnectionError("down"))
    )
    with captured_logs(LOGGER) as records:
        await remove_former_member_menus(make_bot(session), menus, NOBODY)
    assert len(_deleted_for(session, 7)) == 1 + len(SUPPORTED_LOCALES)
    assert await menus.known() == {7}
    assert [(r.levelname, r.args[:2]) for r in records] == [
        ("WARNING", ("discard", "ConnectionError")),
        ("INFO", (7, "startup")),
    ]


@pytest.mark.parametrize("operation", ["known", "add", "discard"])
async def test_a_redis_bug_is_not_swallowed(operation: str) -> None:
    """Only an outage fails open; any other RedisError is a programming error
    that must surface instead of passing for an empty record."""
    redis, menus = await _recorded()
    redis.fail_next_commands(1, error=redis_exc.ResponseError("WRONGTYPE"))
    call = getattr(menus, operation)
    with pytest.raises(redis_exc.ResponseError):
        await (call() if operation == "known" else call(7))


async def test_ids_are_stored_as_one_set_under_the_documented_key() -> None:
    """The key is named in the guides for whoever inspects or clears it by
    hand."""
    redis, _ = await _recorded(10, 20)
    assert role_menu_chats_key(BOT_ID) == f"bot:{BOT_ID}:role_menu_chats"
    assert await redis.smembers(f"bot:{BOT_ID}:role_menu_chats") == {"10", "20"}


async def test_two_bots_sharing_a_redis_keep_separate_records() -> None:
    """Bots started from the template often share one Redis; a shared record
    would let one bot's cleanup remove the other's members."""
    redis = InMemoryRedis()
    first = RoleMenuChats(redis, bot_id=1)
    second = RoleMenuChats(redis, bot_id=2)
    await first.add(10)
    await second.add(20)
    assert await first.known() == {10}
    assert await second.known() == {20}
    await second.discard(10)
    assert await first.known() == {10}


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
        "Role menu removed chat_id=7 source=command reached=True"
    ]


async def test_reset_chat_menu_reports_a_record_it_could_not_drop() -> None:
    """The menu is gone either way; the developer is told the record stays,
    and the next start removes the menu once more, which is harmless."""
    session = FakeTelegramSession()
    redis, menus = await _recorded(7)
    redis.fail_next_commands(1)
    outcome = await reset_chat_menu(make_bot(session), menus, NOBODY, 7)
    assert outcome is MenuReset.RECORD_KEPT
    assert len(_deleted_for(session, 7)) == 1 + len(SUPPORTED_LOCALES)
    assert await menus.known() == {7}


async def test_reset_chat_menu_names_an_unreachable_chat() -> None:
    """Saying "removed" for a chat Telegram refused would claim a change that
    did not happen; the record goes all the same, since nobody sees that menu."""
    session = FakeTelegramSession()
    session.queue(DeleteMyCommands, CHAT_NOT_FOUND)
    _, menus = await _recorded(7)
    with captured_logs(LOGGER) as records:
        outcome = await reset_chat_menu(make_bot(session), menus, NOBODY, 7)
    assert outcome is MenuReset.UNREACHABLE
    assert await menus.known() == set()
    assert [r.getMessage() for r in records] == [
        "Role menu removed chat_id=7 source=command reached=False"
    ]
