import logging
from unittest.mock import AsyncMock
from uuid import UUID

from src.broadcast.repositories import BroadcastRepository
from src.broadcast.usecases.stop_broadcast import StopBroadcastUseCase
from src.core.database.uow import SQLAlchemyUnitOfWork
from tests.fakes.db import FakeAsyncSession
from tests.helpers.logs import captured_logs

BROADCAST_ID = UUID("01900000-0000-7000-8000-000000000001")
LOGGER = "src.broadcast.usecases.stop_broadcast"


async def _stop(requested: bool) -> tuple[bool, FakeAsyncSession]:
    session = FakeAsyncSession()
    broadcasts = AsyncMock(spec=BroadcastRepository)
    broadcasts.request_stop.return_value = requested
    use_case = StopBroadcastUseCase(SQLAlchemyUnitOfWork(session), broadcasts)
    return await use_case.execute(BROADCAST_ID), session


async def test_a_stop_request_logs_one_outcome_line() -> None:
    """Stopping a broadcast changes what users receive: one INFO line, with
    the broadcast's id."""
    with captured_logs(LOGGER) as records:
        requested, session = await _stop(True)
    assert requested
    session.commit.assert_awaited_once()
    assert [(r.levelno, r.getMessage()) for r in records] == [
        (logging.INFO, f"Broadcast stopped broadcast_id={BROADCAST_ID}")
    ]


async def test_a_finished_broadcast_logs_nothing() -> None:
    """Nothing changed when the broadcast had already finished."""
    with captured_logs(LOGGER) as records:
        requested, _ = await _stop(False)
    assert requested is False
    assert records == []
