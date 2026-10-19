from unittest.mock import AsyncMock

from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.methods import DeleteMyCommands, SendMessage
from aiogram.utils.i18n import I18n
from dishka import Provider, Scope, provide
import pytest

from src.core.locales import SUPPORTED_LOCALES
from src.core.telegram.role_menus import RoleMenuChats
from src.main.config import Config
from src.system.schemas import HealthReport
from src.system.services import HealthService
from tests.factories.updates import build_message_update
from tests.fakes.redis import InMemoryRedis
from tests.fakes.telegram import FakeTelegramSession
from tests.helpers.dispatcher import running_bot
from tests.helpers.user import UseCases

DEVELOPER = 42
REPORT = HealthReport(
    status="ok",
    version="1.2.3",
    mode="polling",
    postgres=True,
    redis=True,
    redis_memory_used_ratio=None,
    commit="abc1234",
    outbox_pending=0,
    outbox_oldest_pending_seconds=None,
    task_queue_length=0,
    scheduler_heartbeat_age_seconds=3.0,
)


class HealthStub(Provider):
    def __init__(self) -> None:
        super().__init__()
        self.service = AsyncMock(spec=HealthService)
        self.service.get_report.return_value = REPORT

    @provide(scope=Scope.REQUEST, override=True)
    def health(self) -> HealthService:
        return self.service


class MenuRecord(Provider):
    """The role-menu record on a fake Redis the test can break."""

    def __init__(self, *chat_ids: int) -> None:
        super().__init__()
        self.redis = InMemoryRedis()
        self.menus = RoleMenuChats(self.redis, bot_id=1)
        self._chat_ids = chat_ids

    async def fill(self) -> None:
        for chat_id in self._chat_ids:
            await self.menus.add(chat_id)

    @provide(scope=Scope.APP, override=True)
    def role_menus(self) -> RoleMenuChats:
        return self.menus


def _developer(settings: Config) -> Config:
    return settings.model_copy(
        update={
            "bot": settings.bot.model_copy(
                update={
                    "DEVELOPER_IDS": frozenset({DEVELOPER}),
                    "DEV_ALERT_CHAT_ID": None,
                }
            )
        }
    )


async def test_status_answers_a_developer(settings: Config, i18n: I18n) -> None:
    stub = HealthStub()
    async with running_bot(_developer(settings), i18n, UseCases(), stub) as running:
        await running.feed(build_message_update("/status", user_id=DEVELOPER))
        [reply] = running.session.sent(SendMessage)
    assert "abc1234" in reply.text
    stub.service.get_report.assert_awaited_once()


async def test_status_is_not_there_for_anyone_else(
    settings: Config, i18n: I18n
) -> None:
    """The report names versions and the state of every dependency; a user
    must not even learn the command exists."""
    stub = HealthStub()
    async with running_bot(_developer(settings), i18n, UseCases(), stub) as running:
        await running.feed(build_message_update("/status", user_id=77))
    stub.service.get_report.assert_not_awaited()


async def test_a_test_alert_goes_where_real_alerts_go(
    settings: Config, i18n: I18n
) -> None:
    """Without DEV_ALERT_CHAT_ID alerts go to each developer in private: the
    developer who asked gets the alert, through the alert Bot, and then the
    confirmation."""
    alerts = FakeTelegramSession()
    async with running_bot(
        _developer(settings), i18n, UseCases(), alert_session=alerts
    ) as running:
        await running.feed(build_message_update("/test_alert", user_id=DEVELOPER))
        [confirmation] = running.session.sent(SendMessage)
    [alert] = alerts.sent(SendMessage)
    assert alert.chat_id == DEVELOPER
    assert confirmation.chat_id == DEVELOPER
    assert confirmation.text == "Test alert sent. Not there? The bot log says why."


async def test_a_test_alert_names_the_build_and_only_the_requesters_id(
    settings: Config, i18n: I18n
) -> None:
    """The alert goes out in HTML parse mode, so the configured names are
    escaped; and like every alert it carries an id, never a name."""
    config = _developer(settings)
    config = config.model_copy(
        update={
            "app": config.app.model_copy(
                update={
                    "PROJECT_NAME": "My <bot>",
                    "VERSION": "1.2.3",
                    "COMMIT_SHA": "0123456789ab",
                }
            )
        }
    )
    alerts = FakeTelegramSession()
    async with running_bot(config, i18n, UseCases(), alert_session=alerts) as running:
        await running.feed(
            build_message_update("/test_alert", user_id=DEVELOPER, first_name="Ann")
        )
    [alert] = alerts.sent(SendMessage)
    assert alert.text == (
        "Test alert from <b>My &lt;bot&gt;</b> 1.2.3 (0123456789ab), "
        f"requested by {DEVELOPER}"
    )


async def test_a_repeated_test_alert_is_sent_again(
    settings: Config, i18n: I18n
) -> None:
    """The cooldown is for repeated failures; a developer checking delivery
    twice must see two alerts."""
    alerts = FakeTelegramSession()
    async with running_bot(
        _developer(settings), i18n, UseCases(), alert_session=alerts
    ) as running:
        for _ in range(2):
            await running.feed(build_message_update("/test_alert", user_id=DEVELOPER))
    sent = alerts.sent(SendMessage)
    assert sum("Test alert from" in message.text for message in sent) == 2


async def _reset(
    settings: Config,
    i18n: I18n,
    record: MenuRecord,
    text: str,
    user_id: int,
    *,
    redis_down: bool = False,
) -> tuple[list[DeleteMyCommands], list[SendMessage]]:
    await record.fill()
    if redis_down:
        record.redis.fail_next_commands(1)
    async with running_bot(_developer(settings), i18n, UseCases(), record) as running:
        await running.feed(build_message_update(text, user_id=user_id))
        return running.session.sent(DeleteMyCommands), running.session.sent(SendMessage)


async def test_reset_menu_removes_a_chat_menu(settings: Config, i18n: I18n) -> None:
    """A menu set before the record existed survives every start; the command
    is how a developer clears it for someone who lost their role."""
    record = MenuRecord(7)
    deletes, [reply] = await _reset(settings, i18n, record, "/reset_menu 7", DEVELOPER)
    assert [call.language_code for call in deletes] == [None, *SUPPORTED_LOCALES]
    assert await record.menus.known() == set()
    assert reply.text == "Role menu of chat 7 removed."


async def test_reset_menu_keeps_a_current_member_menu(
    settings: Config, i18n: I18n
) -> None:
    """Removing a member's menu would leave them without one until the next
    start; the reply says so instead."""
    record = MenuRecord(DEVELOPER)
    deletes, [reply] = await _reset(
        settings, i18n, record, f"/reset_menu {DEVELOPER}", DEVELOPER
    )
    assert deletes == []
    assert await record.menus.known() == {DEVELOPER}
    assert reply.text == (
        f"Chat {DEVELOPER} holds a role, so its menu stays: "
        "the next bot restart sets it again."
    )


@pytest.mark.parametrize(
    "text",
    [
        "/reset_menu",
        "/reset_menu <b>abc</b>",
        "/reset_menu 1_000",
        "/reset_menu " + "1" * 23,
        "/reset_menu 9999999999999999999",
        "/reset_menu -9999999999999999999",
        "/reset_menu 0",
    ],
)
async def test_reset_menu_without_a_number_shows_the_usage(
    settings: Config, i18n: I18n, text: str
) -> None:
    """The reply is HTML, and the argument is whatever was typed: the usage
    line never repeats it."""
    record = MenuRecord()
    deletes, [reply] = await _reset(settings, i18n, record, text, DEVELOPER)
    assert deletes == []
    assert reply.text == "Usage: /reset_menu CHAT_ID"


async def test_reset_menu_from_a_non_developer_falls_through(
    settings: Config, i18n: I18n
) -> None:
    """Like every developer command, it must not exist for anyone else."""
    record = MenuRecord(7)
    deletes, replies = await _reset(settings, i18n, record, "/reset_menu 7", 77)
    assert deletes == []
    assert await record.menus.known() == {7}
    assert all("Role menu" not in reply.text for reply in replies)


async def test_reset_menu_says_when_the_record_stays(
    settings: Config, i18n: I18n
) -> None:
    """The menu is gone in Telegram; a developer told plainly that the record
    stays knows the next bot restart will repeat the delete, harmlessly."""
    record = MenuRecord(7)
    deletes, [reply] = await _reset(
        settings, i18n, record, "/reset_menu 7", DEVELOPER, redis_down=True
    )
    assert len(deletes) == 1 + len(SUPPORTED_LOCALES)
    assert await record.menus.known() == {7}
    assert reply.text == (
        "Role menu of chat 7 removed. Redis is unavailable, so the chat stays "
        "on record until the next bot restart clears it."
    )


async def test_reset_menu_says_when_the_chat_is_out_of_reach(
    settings: Config, i18n: I18n
) -> None:
    """Telegram refused the delete, so nothing was removed and the reply must
    not say otherwise; the record goes all the same."""
    record = MenuRecord(7)
    await record.fill()
    async with running_bot(_developer(settings), i18n, UseCases(), record) as running:
        running.session.queue(
            DeleteMyCommands,
            TelegramBadRequest(
                method=DeleteMyCommands(), message="Bad Request: chat not found"
            ),
        )
        await running.feed(build_message_update("/reset_menu 7", user_id=DEVELOPER))
        [reply] = running.session.sent(SendMessage)
    assert await record.menus.known() == set()
    assert reply.text == (
        "Chat 7 not found: it never opened the bot or does not exist; "
        "nothing to remove."
    )


async def test_reset_menu_records_a_chat_that_blocked_the_bot(
    settings: Config, i18n: I18n
) -> None:
    """The menu comes back when the chat unblocks the bot; the reply says the
    delete waits for a start after that, and the record makes it happen."""
    record = MenuRecord()
    async with running_bot(_developer(settings), i18n, UseCases(), record) as running:
        running.session.queue(
            DeleteMyCommands,
            TelegramForbiddenError(
                method=DeleteMyCommands(),
                message="Forbidden: bot was blocked by the user",
            ),
        )
        await running.feed(build_message_update("/reset_menu 7", user_id=DEVELOPER))
        [reply] = running.session.sent(SendMessage)
    assert await record.menus.known() == {7}
    assert reply.text == (
        "Chat 7 has blocked the bot; the first bot restart after it unblocks "
        "removes its menu."
    )


async def test_reset_menu_says_when_a_blocked_chat_was_not_recorded(
    settings: Config, i18n: I18n
) -> None:
    """Without the record no start will remove the menu, so the reply asks for
    the command again instead of promising a cleanup."""
    record = MenuRecord()
    async with running_bot(_developer(settings), i18n, UseCases(), record) as running:
        running.session.queue(
            DeleteMyCommands,
            TelegramForbiddenError(
                method=DeleteMyCommands(),
                message="Forbidden: bot was blocked by the user",
            ),
        )
        # The delete goes to Telegram only, so the SADD is the next Redis call.
        record.redis.fail_next_commands(1)
        await running.feed(build_message_update("/reset_menu 7", user_id=DEVELOPER))
        [reply] = running.session.sent(SendMessage)
    assert await record.menus.known() == set()
    assert reply.text == (
        "Chat 7 has blocked the bot, and the record could not be saved; "
        "run /reset_menu again after it unblocks."
    )
