from datetime import datetime, timezone
import json
import logging
import os
import sys
from typing import Any, TextIO

from src.core.errors.scrubbed import reportable
from src.core.update_context import get_update_context

_LOG_FORMAT = (
    "%(asctime)s [%(levelname)s]|[%(process)d]|[%(update_id)s:%(user_id)s]| "
    "%(name)s: %(message)s"
)
_DATE_FORMAT = "%Y-%m-%d %H:%M:%S"

log_level = getattr(logging, os.environ.get("LOG_LEVEL", "INFO").upper(), logging.INFO)
# Third-party loggers that print task arguments, LLM prompts or S3 requests at
# DEBUG; never below INFO. "httpx2" is the logger name the anthropic and openai
# SDKs use for their HTTP client. botocore logs an S3 request's params (an
# upload's body included) and its signed Authorization header; the boto3,
# aioboto3 and s3transfer layers above it log call arguments.
ARGUMENT_LOGGING_LOGGERS = (
    "taskiq",
    "taskiq_redis",
    "anthropic",
    "openai",
    "httpx2",
    "botocore",
    "aiobotocore",
    "boto3",
    "aioboto3",
    "s3transfer",
)
# The taskiq loggers that log a received message's data at WARNING and up.
TASKIQ_SCRUBBED_LOGGERS = ("taskiq.receiver.receiver", "taskiq.receiver.params_parser")

# Structured JSON logs for log aggregators that parse stdout (e.g. a
# container platform shipping to a log index); text formats stay the default
# for local/dev readability. Accepts the usual boolean spellings
# (1/true/t/yes/y/on, case-insensitive).
LOG_JSON = os.environ.get("LOG_JSON", "false").strip().lower() in {
    "1",
    "true",
    "t",
    "yes",
    "y",
    "on",
}


class UpdateContextFilter(logging.Filter):
    """Stamps every record with the update being handled and its sender.

    Outside an update (startup, shutdown, background work) there is no
    context, so records fall back to "-" rather than missing the fields:
    the formats reference them unconditionally.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        context = get_update_context()
        record.update_id = str(context.update_id) if context else "-"
        record.user_id = (
            str(context.user_id) if context and context.user_id is not None else "-"
        )
        return True


class JsonLogFormatter(logging.Formatter):
    """Renders one JSON object per line instead of the text formats."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": datetime.fromtimestamp(
                record.created, tz=timezone.utc
            ).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
            "update_id": getattr(record, "update_id", "-"),
            "user_id": getattr(record, "user_id", "-"),
            "process": record.process,
        }
        if record.exc_info:
            payload["exc_info"] = self.formatException(record.exc_info)
        return json.dumps(payload, default=str)


def _scrubbed_argument(argument: object) -> object:
    if isinstance(argument, BaseException):
        return reportable(argument)
    # A whole broker message as it arrived, task arguments included.
    if isinstance(argument, (bytes, bytearray, memoryview)):
        return f"<{len(argument)} bytes>"
    return argument


class TaskiqRecordScrubber(logging.Filter):
    """Keeps task arguments out of what taskiq's receiver logs at WARNING: a
    message it cannot parse is logged as its raw bytes, and both that line and
    an argument that fails its annotation carry pydantic's error, which quotes
    the input it rejected. Task errors are scrubbed before they leave the task
    (`src/core/tasks/registry.py`)."""

    def filter(self, record: logging.LogRecord) -> bool:
        if record.exc_info and record.exc_info[1] is not None:
            error = reportable(record.exc_info[1])
            record.exc_info = (type(error), error, error.__traceback__)
        if isinstance(record.args, dict):
            record.args = {
                key: _scrubbed_argument(value) for key, value in record.args.items()
            }
        elif record.args:
            record.args = tuple(_scrubbed_argument(item) for item in record.args)
        return True


def _build_formatter(fmt: str) -> logging.Formatter:
    if LOG_JSON:
        return JsonLogFormatter()
    return logging.Formatter(fmt, _DATE_FORMAT)


def _build_stream_handler(fmt: str) -> logging.StreamHandler[TextIO]:
    handler = logging.StreamHandler(sys.stdout)
    handler.setLevel(log_level)
    handler.setFormatter(_build_formatter(fmt))
    handler.addFilter(UpdateContextFilter())
    return handler


def get_logger(name: str) -> logging.Logger:
    """Stdout-only logger. Containers own log shipping; files and rotation
    are deliberately not this process's job."""
    logger = logging.getLogger(name)
    if logger.handlers:
        return logger
    logger.setLevel(log_level)
    logger.addHandler(_build_stream_handler(_LOG_FORMAT))
    logger.propagate = False
    return logger


def setup_logging() -> None:
    """Give loggers that are not ours (aiogram, SQLAlchemy, asyncio) the same
    stdout handler, format and update stamp. Idempotent.

    Our own loggers keep their handler and do not propagate (get_logger), so
    nothing is printed twice.
    """
    # taskiq logs every task's arguments at DEBUG (kicker, receiver,
    # taskiq_redis), the LLM SDKs their request options, prompt included, and
    # botocore an S3 request with its body and credentials: with
    # LOG_LEVEL=DEBUG they would reach stdout.
    for name in ARGUMENT_LOGGING_LOGGERS:
        logging.getLogger(name).setLevel(max(log_level, logging.INFO))
    # A logger's filters see only the records created on it, not its children's.
    for name in TASKIQ_SCRUBBED_LOGGERS:
        taskiq_logger = logging.getLogger(name)
        if not any(isinstance(f, TaskiqRecordScrubber) for f in taskiq_logger.filters):
            taskiq_logger.addFilter(TaskiqRecordScrubber())
    # aiogram's per-update INFO line; the update line of UpdateLogMiddleware
    # replaces it at DEBUG, and production on INFO writes no line per update.
    logging.getLogger("aiogram.event").setLevel(max(log_level, logging.WARNING))
    root = logging.getLogger()
    if any(
        isinstance(f, UpdateContextFilter) for h in root.handlers for f in h.filters
    ):
        return
    root.setLevel(log_level)
    root.addHandler(_build_stream_handler(_LOG_FORMAT))
