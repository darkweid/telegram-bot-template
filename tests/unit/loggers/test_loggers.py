from collections.abc import Iterator
import json
import logging
import sys

import pytest
from taskiq import InMemoryBroker
from taskiq.receiver import Receiver

import loggers
from src.core.update_context import UpdateContext, bind_update_context
from tests.helpers.logs import captured_logs


@pytest.fixture(autouse=True)
def _reset_json_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    # LOG_JSON is read once at import time into a module-level flag; tests
    # that flip it monkeypatch the flag directly rather than re-importing.
    monkeypatch.setattr(loggers, "LOG_JSON", False)


def _make_test_logger(name: str) -> logging.Logger:
    logger = logging.getLogger(name)
    logger.handlers = []
    logger.setLevel(logging.DEBUG)
    logger.propagate = False
    logger.addHandler(loggers._build_stream_handler(loggers._LOG_FORMAT))
    return logger


def _last_record_via_capture(logger: logging.Logger) -> logging.LogRecord:
    # Relies on the stamping handler (and its UpdateContextFilter) running
    # before this capture handler: handlers run in the order they were added.
    captured: list[logging.LogRecord] = []

    class _Capture(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            captured.append(record)

    handler = _Capture()
    logger.addHandler(handler)
    try:
        logger.info("hello")
    finally:
        logger.removeHandler(handler)
    return captured[-1]


def test_update_filter_defaults_to_dashes_outside_an_update() -> None:
    logger = _make_test_logger("test.logger.no_context")
    record = _last_record_via_capture(logger)
    assert record.update_id == "-"
    assert record.user_id == "-"


def test_update_filter_reads_the_bound_context() -> None:
    logger = _make_test_logger("test.logger.with_context")
    context = UpdateContext(update_id=5, update_type="message", user_id=9)
    with bind_update_context(context):
        record = _last_record_via_capture(logger)
    assert record.update_id == "5"
    assert record.user_id == "9"


def test_update_filter_marks_a_missing_user_with_a_dash() -> None:
    logger = _make_test_logger("test.logger.no_user")
    with bind_update_context(UpdateContext(update_id=5, update_type="poll")):
        record = _last_record_via_capture(logger)
    assert record.update_id == "5"
    assert record.user_id == "-"


def test_get_logger_attaches_update_filter_to_its_handler() -> None:
    logger = loggers.get_logger("test.logger.get_logger_filter")
    handler = logger.handlers[0]
    assert any(isinstance(f, loggers.UpdateContextFilter) for f in handler.filters)


def test_json_formatter_round_trips_exact_field_set() -> None:
    logger = _make_test_logger("test.logger.json")
    with bind_update_context(
        UpdateContext(update_id=5, update_type="message", user_id=9)
    ):
        record = _last_record_via_capture(logger)

    formatter = loggers.JsonLogFormatter()
    formatted = formatter.format(record)
    payload = json.loads(formatted)

    assert set(payload) == {
        "timestamp",
        "level",
        "logger",
        "message",
        "update_id",
        "user_id",
        "process",
    }
    assert payload["level"] == "INFO"
    assert payload["logger"] == "test.logger.json"
    assert payload["message"] == "hello"
    assert payload["update_id"] == "5"
    assert payload["user_id"] == "9"
    assert isinstance(payload["process"], int)


def test_json_formatter_includes_exc_info_when_present() -> None:
    formatter = loggers.JsonLogFormatter()
    logger = logging.getLogger("test.logger.json_exc")
    try:
        raise ValueError("boom")
    except ValueError:
        record = logger.makeRecord(
            logger.name,
            logging.ERROR,
            __file__,
            0,
            "failure",
            (),
            exc_info=sys.exc_info(),
        )
    record.update_id = "-"
    record.user_id = "-"
    formatted = formatter.format(record)
    payload = json.loads(formatted)

    assert "exc_info" in payload
    assert "ValueError: boom" in payload["exc_info"]


def test_json_formatter_omits_exc_info_when_absent() -> None:
    formatter = loggers.JsonLogFormatter()
    logger = logging.getLogger("test.logger.json_no_exc")
    record = logger.makeRecord(
        logger.name, logging.INFO, __file__, 0, "fine", (), exc_info=None
    )
    record.update_id = "-"
    record.user_id = "-"
    formatted = formatter.format(record)
    payload = json.loads(formatted)

    assert "exc_info" not in payload


def test_get_logger_uses_json_formatter_when_log_json_enabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(loggers, "LOG_JSON", True)
    handler = loggers._build_stream_handler(loggers._LOG_FORMAT)
    assert isinstance(handler.formatter, loggers.JsonLogFormatter)


def test_get_logger_uses_text_formatter_when_log_json_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(loggers, "LOG_JSON", False)
    handler = loggers._build_stream_handler(loggers._LOG_FORMAT)
    assert isinstance(handler.formatter, logging.Formatter)
    assert not isinstance(handler.formatter, loggers.JsonLogFormatter)


def test_setup_logging_routes_third_party_loggers_through_one_handler() -> None:
    root = logging.getLogger()
    saved_handlers, saved_level = root.handlers[:], root.level
    captured: list[logging.LogRecord] = []

    class _Capture(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            captured.append(record)

    try:
        root.handlers.clear()
        loggers.setup_logging()
        # Idempotent: a second call must not add a second handler.
        loggers.setup_logging()
        assert len(root.handlers) == 1
        assert any(
            isinstance(f, loggers.UpdateContextFilter) for f in root.handlers[0].filters
        )

        # Added after the stamping handler, so it sees the stamped record.
        root.addHandler(_Capture())
        with bind_update_context(
            UpdateContext(update_id=5, update_type="message", user_id=9)
        ):
            logging.getLogger("third.party").warning("hello")
        assert [(r.update_id, r.user_id) for r in captured] == [("5", "9")]
    finally:
        root.handlers[:] = saved_handlers
        root.setLevel(saved_level)


def test_task_arguments_stay_out_of_debug_logs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """taskiq's kicker and receiver log every task's arguments, the LLM SDKs
    their request options with the prompt, and botocore an S3 request's
    params, body and signed headers, at DEBUG; LOG_LEVEL=DEBUG must not
    print them."""
    root = logging.getLogger()
    saved_handlers, saved_level = root.handlers[:], root.level
    saved_levels = {
        name: logging.getLogger(name).level for name in loggers.ARGUMENT_LOGGING_LOGGERS
    }
    seen: list[str] = []

    class _Capture(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            seen.append(record.getMessage())

    monkeypatch.setattr(loggers, "log_level", logging.DEBUG)
    try:
        root.handlers.clear()
        loggers.setup_logging()
        root.addHandler(_Capture())
        assert root.isEnabledFor(logging.DEBUG)
        for name in (
            "taskiq.kicker",
            "taskiq.receiver.receiver",
            "taskiq_redis.x",
            "anthropic._base_client",
            "openai._base_client",
            "httpx2",
            "botocore.endpoint",
            "aiobotocore.endpoint",
            "boto3.resources.action",
            "aioboto3.resources.action",
            "s3transfer.tasks",
        ):
            assert not logging.getLogger(name).isEnabledFor(logging.DEBUG)
            assert logging.getLogger(name).isEnabledFor(logging.INFO)
            logging.getLogger(name).debug("Request options: my diary entry")
        assert seen == []
    finally:
        root.handlers[:] = saved_handlers
        root.setLevel(saved_level)
        for name, level in saved_levels.items():
            logging.getLogger(name).setLevel(level)


@pytest.mark.parametrize("level", [logging.DEBUG, logging.INFO])
def test_aiogram_update_lines_stay_out_below_warning(
    monkeypatch: pytest.MonkeyPatch, level: int
) -> None:
    """aiogram logs every update at INFO; production on INFO must not write a
    line per update, and at DEBUG the update line of our own replaces it."""
    root = logging.getLogger()
    event_logger = logging.getLogger("aiogram.event")
    saved_handlers, saved_level = root.handlers[:], root.level
    saved_event_level = event_logger.level
    saved_levels = {
        name: logging.getLogger(name).level for name in loggers.ARGUMENT_LOGGING_LOGGERS
    }
    monkeypatch.setattr(loggers, "log_level", level)
    try:
        root.handlers.clear()
        loggers.setup_logging()
        assert event_logger.level >= logging.WARNING
        assert not event_logger.isEnabledFor(logging.INFO)
    finally:
        root.handlers[:] = saved_handlers
        root.setLevel(saved_level)
        event_logger.setLevel(saved_event_level)
        for name, saved in saved_levels.items():
            logging.getLogger(name).setLevel(saved)


@pytest.fixture
def scrubbed_taskiq_logs() -> Iterator[None]:
    """setup_logging as a worker runs it, twice, with every logger it touches
    restored afterwards."""
    root = logging.getLogger()
    saved_handlers, saved_level = root.handlers[:], root.level
    saved_filters = {
        name: logging.getLogger(name).filters[:]
        for name in loggers.TASKIQ_SCRUBBED_LOGGERS
    }
    saved_levels = {
        name: logging.getLogger(name).level
        for name in (*loggers.ARGUMENT_LOGGING_LOGGERS, "aiogram.event")
    }
    try:
        loggers.setup_logging()
        loggers.setup_logging()
        yield
    finally:
        root.handlers[:] = saved_handlers
        root.setLevel(saved_level)
        for name, filters in saved_filters.items():
            logging.getLogger(name).filters[:] = filters
        for name, level in saved_levels.items():
            logging.getLogger(name).setLevel(level)


def _rendered(records: list[logging.LogRecord]) -> str:
    # WARNING and up: the DEBUG lines that print arguments stay below the INFO
    # floor of ARGUMENT_LOGGING_LOGGERS. The traceback too: a handler prints
    # the exception's text under the line.
    formatter = logging.Formatter()
    return "\n".join(
        formatter.format(record)
        for record in records
        if record.levelno >= logging.WARNING
    )


def _message(**fields: object) -> bytes:
    return json.dumps(
        {"task_id": "1", "task_name": "x", "labels": {}, "args": [], "kwargs": {}}
        | fields
    ).encode()


def test_setup_logging_adds_one_scrubber_per_taskiq_logger(
    scrubbed_taskiq_logs: None,
) -> None:
    for name in loggers.TASKIQ_SCRUBBED_LOGGERS:
        filters = logging.getLogger(name).filters
        assert sum(isinstance(f, loggers.TaskiqRecordScrubber) for f in filters) == 1


def test_the_scrubber_also_reads_arguments_passed_as_a_mapping() -> None:
    """The logging API takes its arguments as a tuple or as one mapping, and a
    taskiq release may switch a call to the other form."""
    record = logging.LogRecord(
        "taskiq.receiver.receiver",
        logging.WARNING,
        __file__,
        1,
        "Cannot parse message: %(message)s",
        ({"message": b"my diary entry"},),
        None,
    )
    loggers.TaskiqRecordScrubber().filter(record)
    assert record.getMessage() == "Cannot parse message: <14 bytes>"


@pytest.mark.parametrize(
    ("message", "line_start"),
    [
        (b'{"args": ["my diary entry"]', "Cannot parse message: <27 bytes>."),
        (
            _message(args={"note": "my diary entry"}),
            "Cannot parse message: <",
        ),
    ],
    ids=["broken-json", "invalid-field"],
)
async def test_a_message_taskiq_cannot_parse_is_logged_without_its_data(
    scrubbed_taskiq_logs: None, message: bytes, line_start: str
) -> None:
    """taskiq logs a message it cannot parse at WARNING as the bytes it took
    off the broker and with pydantic's error, which quotes the rejected field;
    task arguments are user data."""
    receiver = Receiver(broker=InMemoryBroker(), run_startup=False)
    with captured_logs("taskiq.receiver.receiver") as records:
        await receiver.callback(message)

    assert records[0].getMessage().startswith(line_start)
    assert "my diary entry" not in _rendered(records)


async def test_an_argument_that_fails_its_annotation_is_logged_without_its_value(
    scrubbed_taskiq_logs: None,
) -> None:
    """taskiq parses each argument by the task's annotation and logs a failure
    at WARNING with pydantic's error, which quotes the value."""
    broker = InMemoryBroker()
    broker.register_task(_takes_a_number, task_name="takes_a_number")
    receiver = Receiver(broker=broker, run_startup=False)
    with captured_logs("taskiq.receiver.params_parser") as records:
        await receiver.callback(
            _message(task_name="takes_a_number", args=["my diary entry"])
        )

    rendered = _rendered(records)
    assert "Can't parse argument 0 for task takes_a_number" in rendered
    assert "my diary entry" not in rendered


async def _takes_a_number(value: int) -> None:
    pass
