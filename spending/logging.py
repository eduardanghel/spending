"""Structured JSON logging for Cloud Logging and Error Reporting."""

import json
import logging
import os
import traceback
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime
from types import TracebackType
from typing import Any, Literal

from spending.errors import SafeError

ERROR_EVENT_TYPE = (
    "type.googleapis.com/google.devtools.clouderrorreporting.v1beta1.ReportedErrorEvent"
)


@dataclass(frozen=True)
class TraceContext:
    trace_id: str
    span_id: str | None


current_trace: ContextVar[TraceContext | None] = ContextVar("current_trace", default=None)


def _rfc3339(created: float) -> str:
    return datetime.fromtimestamp(created, UTC).isoformat().replace("+00:00", "Z")


def _service_name() -> str:
    return os.environ.get("K_SERVICE") or os.environ.get("CLOUD_RUN_JOB") or "local"


def _redact_chain(node: traceback.TracebackException, exc: BaseException, seen: set[int]) -> None:
    """Replace the message of every non-SafeError in the chain, in place."""
    if id(node) in seen:
        return
    seen.add(id(node))
    if not isinstance(exc, SafeError):
        # The type name is printed by traceback itself; only the message is replaced.
        # `_str` is a private attribute of Python 3.13's TracebackException.
        node._str = "<redacted>"  # type: ignore[attr-defined]
        node.__notes__ = None  # notes are free text too
    if node.__cause__ is not None and exc.__cause__ is not None:
        _redact_chain(node.__cause__, exc.__cause__, seen)
    if node.__context__ is not None and exc.__context__ is not None:
        _redact_chain(node.__context__, exc.__context__, seen)
    if node.exceptions is not None and isinstance(exc, BaseExceptionGroup):
        for sub_node, sub_exc in zip(node.exceptions, exc.exceptions, strict=True):
            _redact_chain(sub_node, sub_exc, seen)


class JsonFormatter(logging.Formatter):
    """One JSON object per record. Only `record.fields` is emitted beyond the basics.

    Exception messages are redacted unless the exception is a `SafeError`, because messages
    from Postgres and parsers often quote the failing row.
    """

    def formatException(
        self,
        ei: tuple[type[BaseException], BaseException, TracebackType | None]
        | tuple[None, None, None],
    ) -> str:
        exc_type, exc, tb = ei
        if exc is None or exc_type is None:
            return ""
        te = traceback.TracebackException(exc_type, exc, tb, capture_locals=False)
        _redact_chain(te, exc, set())
        return "".join(te.format()).rstrip("\n")

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "severity": record.levelname,
            "message": record.getMessage(),
            "logger": record.name,
            "time": _rfc3339(record.created),
            "serviceContext": {
                "service": _service_name(),
                "version": os.environ.get("APP_VERSION", ""),
            },
        }
        trace = current_trace.get()
        project = os.environ.get("GOOGLE_CLOUD_PROJECT")
        if trace is not None and project:
            payload["logging.googleapis.com/trace"] = f"projects/{project}/traces/{trace.trace_id}"
            if trace.span_id is not None:
                payload["logging.googleapis.com/spanId"] = trace.span_id
        if record.exc_info:
            payload["stack_trace"] = self.formatException(record.exc_info)
            payload["@type"] = ERROR_EVENT_TYPE
        fields = getattr(record, "fields", None)
        if isinstance(fields, dict):
            payload["fields"] = fields
        return json.dumps(payload, default=str)


class DowngradeToWarning(logging.Filter):
    """Log a record at WARNING and drop its exception.

    Django logs a refused Host header at ERROR with the exception attached, so every probe
    with a made-up Host would open an Error Reporting event. The 400 still goes back.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        if record.levelno > logging.WARNING:
            record.levelno, record.levelname = logging.WARNING, "WARNING"
        record.exc_info = None
        record.exc_text = None
        return True


def logging_config(level: str, fmt: Literal["json", "text"]) -> dict[str, Any]:
    """A dictConfig shared by Django settings and gunicorn."""
    return {
        "version": 1,
        "disable_existing_loggers": False,
        "formatters": {
            "json": {"()": "spending.logging.JsonFormatter"},
            "text": {"format": "%(asctime)s %(levelname)s %(name)s %(message)s"},
        },
        "filters": {"to_warning": {"()": "spending.logging.DowngradeToWarning"}},
        "handlers": {
            "console": {
                "class": "logging.StreamHandler",
                "stream": "ext://sys.stdout",
                "formatter": fmt,
            },
        },
        "root": {"handlers": ["console"], "level": level},
        # Gunicorn merges this dict shallowly over its own defaults, so its loggers must be
        # redefined here or they keep its text formatter. No handlers: they propagate to root.
        "loggers": {
            "gunicorn.error": {"handlers": [], "propagate": True},
            # Access lines are INFO; TraceMiddleware already logs one line per request.
            "gunicorn.access": {"handlers": [], "level": "WARNING", "propagate": True},
            # httpx logs every request's full URL at INFO, and an APNs URL carries the device token.
            "httpx": {"handlers": [], "level": "WARNING", "propagate": True},
            "httpcore": {"handlers": [], "level": "WARNING", "propagate": True},
            # Only this one: other django.security loggers keep their level.
            "django.security.DisallowedHost": {"filters": ["to_warning"], "propagate": True},
            # The MT940 parser logs a tag it can't read, raw value and all, at ERROR: a
            # statement row's amount and merchant. The importer refuses such a file as
            # bad_file and logs that instead.
            "mt940": {"level": "CRITICAL", "propagate": True},
            # pdfminer quotes a content-stream operand it can't use, such as a string where
            # a number belongs, at WARNING with %r: that string is text drawn on the page.
            # pdfplumber quotes a metadata value's parse error. Neither logs at CRITICAL,
            # and the PDF importers refuse a file they can't read as bad_file.
            "pdfminer": {"level": "CRITICAL", "propagate": True},
            "pdfplumber": {"level": "CRITICAL", "propagate": True},
        },
    }
