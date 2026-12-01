import io
import json
import logging
from collections.abc import Callable, Iterator
from typing import Any

import pytest
from django.db import IntegrityError, transaction

from connections.models import Account
from spending.errors import SafeError
from spending.logging import JsonFormatter, TraceContext, current_trace, logging_config
from tests.factories import TransactionFactory

# Built at runtime so the canary never appears in the source lines a traceback prints.
CANARY = "CANARY" + "-7f3a"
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
    assert "ValueError: <redacted>" in data["stack_trace"]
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


def _settings_with_env(monkeypatch: pytest.MonkeyPatch, **env: str) -> Any:
    import importlib

    import spending.settings as settings_module

    for key in ("ENVIRONMENT", "LOG_FORMAT", "LOG_LEVEL"):
        monkeypatch.delenv(key, raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    return importlib.reload(settings_module)


@pytest.fixture
def reload_settings() -> Iterator[None]:
    yield
    import importlib

    import spending.settings as settings_module

    importlib.reload(settings_module)


def test_settings_use_json_formatter() -> None:
    from django.conf import settings

    assert settings.LOGGING["formatters"]["json"]["()"] == "spending.logging.JsonFormatter"
    assert settings.LOGGING["handlers"]["console"]["formatter"] == "json"


@pytest.mark.usefixtures("reload_settings")
def test_text_format_honoured_only_locally(monkeypatch: pytest.MonkeyPatch) -> None:
    s = _settings_with_env(monkeypatch, ENVIRONMENT="local", LOG_FORMAT="text")
    assert s.LOGGING["handlers"]["console"]["formatter"] == "text"
    s = _settings_with_env(monkeypatch, LOG_FORMAT="text")  # ENVIRONMENT defaults to local
    assert s.LOGGING["handlers"]["console"]["formatter"] == "text"
    for env in ("ci", "staging", "prod"):
        s = _settings_with_env(
            monkeypatch,
            ENVIRONMENT=env,
            LOG_FORMAT="text",
            DJANGO_SECRET_KEY="x",  # noqa: S106
            ALLOWED_HOSTS="api.example",
            API_BASE_URL="https://api.example",
        )
        assert s.LOGGING["handlers"]["console"]["formatter"] == "json"


@pytest.mark.usefixtures("reload_settings")
def test_log_level_from_env_defaults_to_info(monkeypatch: pytest.MonkeyPatch) -> None:
    assert _settings_with_env(monkeypatch).LOGGING["root"]["level"] == "INFO"
    assert _settings_with_env(monkeypatch, LOG_LEVEL="DEBUG").LOGGING["root"]["level"] == "DEBUG"


def test_unhandled_view_error_logged_with_stack_trace(caplog: pytest.LogCaptureFixture) -> None:
    from django.test import Client, override_settings

    with (
        override_settings(ROOT_URLCONF="tests.urls_boom"),
        caplog.at_level(logging.ERROR, logger="django.request"),
    ):
        response = Client(raise_request_exception=False).get("/boom/")
    assert response.status_code == 500
    records = [r for r in caplog.records if r.name == "django.request" and r.exc_info]
    assert records
    assert "stack_trace" in JsonFormatter().format(records[0])


def _load_gunicorn_conf() -> Any:
    import importlib.util
    from pathlib import Path

    path = Path(__file__).resolve().parent.parent / "gunicorn.conf.py"
    spec = importlib.util.spec_from_file_location("repo_gunicorn_conf", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_gunicorn_conf_uses_same_config(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PORT", "9123")
    conf = _load_gunicorn_conf()
    assert conf.logconfig_dict["formatters"]["json"]["()"] == "spending.logging.JsonFormatter"
    assert conf.bind == "0.0.0.0:9123"
    assert (conf.workers, conf.threads, conf.timeout) == (2, 4, 120)
    assert conf.accesslog is None


def test_gunicorn_loggers_route_to_root_handler() -> None:
    loggers = logging_config("INFO", "json")["loggers"]
    for name in ("gunicorn.error", "gunicorn.access"):
        assert loggers[name]["handlers"] == []
        assert loggers[name]["propagate"] is True
    assert loggers["gunicorn.access"]["level"] == "WARNING"


@pytest.mark.parametrize("name", ["pdfminer", "pdfplumber"])
def test_pdf_library_loggers_are_silenced_below_critical(name: str) -> None:
    # Both libraries can quote text drawn on a statement page. pdfplumber's metadata warning
    # has no fixture that triggers it, so only this pins its level.
    loggers = logging_config("INFO", "json")["loggers"]
    assert loggers[name]["level"] == "CRITICAL"
    assert loggers[name]["propagate"] is True


@pytest.fixture
def logged() -> Iterator[Callable[[], dict[str, Any]]]:
    """Attach a JSON handler to a test logger and return a reader for its one line."""
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(JsonFormatter())
    logger = logging.getLogger("tests.redact")
    logger.addHandler(handler)
    logger.propagate = False

    def read() -> dict[str, Any]:
        parsed: dict[str, Any] = json.loads(stream.getvalue().strip().splitlines()[-1])
        return parsed

    yield read
    logger.removeHandler(handler)
    logger.propagate = True


def test_exception_message_is_redacted(logged: Callable[[], dict[str, Any]]) -> None:
    try:
        raise ValueError(CANARY + " merchant text")
    except ValueError:
        logging.getLogger("tests.redact").exception("boom")
    record = logged()
    assert CANARY not in json.dumps(record)
    assert "ValueError: <redacted>" in record["stack_trace"]
    assert record["stack_trace"].startswith("Traceback (most recent call last):")


def test_safe_error_keeps_its_message(logged: Callable[[], dict[str, Any]]) -> None:
    try:
        raise SafeError("connection 4: auth_failed")
    except SafeError:
        logging.getLogger("tests.redact").exception("boom")
    assert "SafeError: connection 4: auth_failed" in logged()["stack_trace"]


def test_chained_cause_is_redacted_too(logged: Callable[[], dict[str, Any]]) -> None:
    try:
        try:
            raise ValueError(CANARY)
        except ValueError as exc:
            raise SafeError("connection 4: sync_failed") from exc
    except SafeError:
        logging.getLogger("tests.redact").exception("boom")
    record = logged()
    assert CANARY not in json.dumps(record)
    assert "ValueError: <redacted>" in record["stack_trace"]
    assert "connection 4: sync_failed" in record["stack_trace"]


def test_chained_context_is_redacted_too(logged: Callable[[], dict[str, Any]]) -> None:
    try:
        try:
            raise ValueError(CANARY)
        except ValueError:
            raise SafeError("connection 4: sync_failed") from None
    except SafeError:
        logging.getLogger("tests.redact").exception("boom")
    assert CANARY not in json.dumps(logged())

    try:
        try:
            raise KeyError(CANARY)
        except KeyError:
            raise SafeError("connection 4: sync_failed")  # noqa: B904
    except SafeError:
        logging.getLogger("tests.redact").exception("boom")
    record = logged()
    assert CANARY not in json.dumps(record)
    assert "KeyError: <redacted>" in record["stack_trace"]


@pytest.mark.django_db
def test_db_error_message_is_redacted(
    account: Account, logged: Callable[[], dict[str, Any]]
) -> None:
    try:
        with transaction.atomic():
            TransactionFactory.create(account=account, currency="gbp", merchant=CANARY)
    except IntegrityError:
        logging.getLogger("tests.redact").exception("boom")
    record = logged()
    assert CANARY not in json.dumps(record)
    assert "IntegrityError: <redacted>" in record["stack_trace"]


def test_exception_group_members_are_redacted(logged: Callable[[], dict[str, Any]]) -> None:
    try:
        raise ExceptionGroup("g", [ValueError(CANARY), SafeError("connection 4: auth_failed")])
    except ExceptionGroup:
        logging.getLogger("tests.redact").exception("boom")
    record = logged()
    assert CANARY not in json.dumps(record)
    assert "ValueError: <redacted>" in record["stack_trace"]
    assert "connection 4: auth_failed" in record["stack_trace"]
