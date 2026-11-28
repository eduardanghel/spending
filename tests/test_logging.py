import json
import logging
from collections.abc import Iterator
from typing import Any

import pytest

from spending.logging import JsonFormatter, TraceContext, current_trace, logging_config

ERROR_TYPE = "type.googleapis.com/google.devtools.clouderrorreporting.v1beta1.ReportedErrorEvent"


def make_record(
    msg: str = "hello",
    level: int = logging.INFO,
    exc_info: Any = None,
    extra: dict[str, Any] | None = None,
) -> logging.LogRecord:
    record = logging.LogRecord("spending.test", level, __file__, 1, msg, None, exc_info)
    for key, value in (extra or {}).items():
        setattr(record, key, value)
    return record


def fmt(record: logging.LogRecord) -> dict[str, Any]:
    out = JsonFormatter().format(record)
    assert "\n" not in out
    parsed: dict[str, Any] = json.loads(out)
    return parsed


@pytest.fixture(autouse=True)
def clean_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    for name in ("GOOGLE_CLOUD_PROJECT", "K_SERVICE", "CLOUD_RUN_JOB", "APP_VERSION"):
        monkeypatch.delenv(name, raising=False)
    token = current_trace.set(None)
    yield
    current_trace.reset(token)


def test_one_json_line_per_record() -> None:
    data = fmt(make_record("two\nlines"))
    assert data["message"] == "two\nlines"
    assert data["logger"] == "spending.test"
    assert data["time"].endswith("Z")


@pytest.mark.parametrize("name", ["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"])
def test_severity_mapping(name: str) -> None:
    assert fmt(make_record(level=getattr(logging, name)))["severity"] == name


def test_exception_has_stack_trace_and_error_type() -> None:
    try:
        raise ValueError("boom")
    except ValueError:
        import sys

        record = make_record(level=logging.ERROR, exc_info=sys.exc_info())
    data = fmt(record)
    assert "Traceback" in data["stack_trace"]
    assert data["@type"] == ERROR_TYPE


def test_no_error_type_without_exception() -> None:
    data = fmt(make_record())
    assert "@type" not in data
    assert "stack_trace" not in data


def test_trace_field_when_project_and_context_set(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "p")
    current_trace.set(TraceContext("abc", "00f067aa0ba902b7"))
    data = fmt(make_record())
    assert data["logging.googleapis.com/trace"] == "projects/p/traces/abc"
    assert data["logging.googleapis.com/spanId"] == "00f067aa0ba902b7"


def test_span_id_omitted_when_none(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "p")
    current_trace.set(TraceContext("abc", None))
    data = fmt(make_record())
    assert data["logging.googleapis.com/trace"] == "projects/p/traces/abc"
    assert "logging.googleapis.com/spanId" not in data


def test_no_trace_field_without_project() -> None:
    current_trace.set(TraceContext("abc", "00f067aa0ba902b7"))
    data = fmt(make_record())
    assert "logging.googleapis.com/trace" not in data
    assert "logging.googleapis.com/spanId" not in data


def test_no_trace_field_without_context(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "p")
    assert "logging.googleapis.com/trace" not in fmt(make_record())


def test_service_context(monkeypatch: pytest.MonkeyPatch) -> None:
    assert fmt(make_record())["serviceContext"] == {"service": "local", "version": ""}
    monkeypatch.setenv("APP_VERSION", "v1")
    monkeypatch.setenv("CLOUD_RUN_JOB", "sync")
    assert fmt(make_record())["serviceContext"] == {"service": "sync", "version": "v1"}
    monkeypatch.setenv("K_SERVICE", "api")
    assert fmt(make_record())["serviceContext"] == {"service": "api", "version": "v1"}


def test_only_opt_in_fields_emitted() -> None:
    data = fmt(make_record(extra={"merchant": "X"}))
    assert "merchant" not in data
    assert "X" not in json.dumps(data)
    data = fmt(make_record(extra={"fields": {"count": 3}}))
    assert data["fields"] == {"count": 3}


def test_fields_cannot_overwrite_core_keys() -> None:
    data = fmt(make_record(extra={"fields": {"severity": "FAKE"}}))
    assert data["severity"] == "INFO"
    assert data["fields"] == {"severity": "FAKE"}


def test_logging_config_json() -> None:
    cfg = logging_config("INFO", "json")
    assert cfg["version"] == 1
    assert cfg["disable_existing_loggers"] is False
    assert cfg["formatters"]["json"]["()"] == "spending.logging.JsonFormatter"
    assert cfg["handlers"]["console"]["formatter"] == "json"
    assert cfg["handlers"]["console"]["stream"] == "ext://sys.stdout"
    assert cfg["root"] == {"handlers": ["console"], "level": "INFO"}


def test_logging_config_text() -> None:
    cfg = logging_config("DEBUG", "text")
    assert cfg["handlers"]["console"]["formatter"] == "text"
    assert cfg["root"]["level"] == "DEBUG"
    assert "format" in cfg["formatters"]["text"]
