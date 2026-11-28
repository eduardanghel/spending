"""Structured JSON logging for Cloud Logging and Error Reporting."""

import json
import logging
import os
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal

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


class JsonFormatter(logging.Formatter):
    """One JSON object per record. Only `record.fields` is emitted beyond the basics."""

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


def logging_config(level: str, fmt: Literal["json", "text"]) -> dict[str, Any]:
    """A dictConfig shared by Django settings and gunicorn."""
    return {
        "version": 1,
        "disable_existing_loggers": False,
        "formatters": {
            "json": {"()": "spending.logging.JsonFormatter"},
            "text": {"format": "%(asctime)s %(levelname)s %(name)s %(message)s"},
        },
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
        },
    }
