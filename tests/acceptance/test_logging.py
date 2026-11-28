import json
import logging
import os
import secrets
import sys

import pytest

from spending.logging import ERROR_EVENT_TYPE, JsonFormatter
from tests.acceptance.conftest import Fetch


def _root_json_formatter() -> JsonFormatter:
    for handler in logging.getLogger().handlers:
        if isinstance(handler.formatter, JsonFormatter):
            return handler.formatter
    raise AssertionError("no root handler uses JsonFormatter")


def test_deployed_logging_is_json(django_settings: None) -> None:
    formatter = _root_json_formatter()
    record = logging.LogRecord("acceptance", logging.INFO, __file__, 1, "hello", None, None)
    payload = json.loads(formatter.format(record))
    assert payload["severity"] == "INFO"
    assert payload["serviceContext"]["version"] == os.environ["APP_VERSION"]


def test_traced_request_is_served(fetch: Fetch) -> None:
    trace_id = secrets.token_hex(16)
    span_id = secrets.token_hex(8)
    resp = fetch("/health", headers={"traceparent": f"00-{trace_id}-{span_id}-01"})
    assert resp.status == 200
    print(f"ACCEPTANCE_TRACE_ID={trace_id}")


def test_error_event_is_logged(django_settings: None, capsys: pytest.CaptureFixture[str]) -> None:
    message = f"acceptance-error-{os.environ['APP_VERSION']}"
    formatter = _root_json_formatter()
    # Pytest captures stdout, and the deployed root handler holds the capture buffer.
    # Log with capture suspended, to the real stdout, so the line reaches Cloud Logging
    # once at log time and not again in the -rA reprint.
    handler = logging.StreamHandler(sys.__stdout__)
    handler.setFormatter(formatter)
    seen: list[logging.LogRecord] = []

    def _remember(rec: logging.LogRecord) -> bool:
        seen.append(rec)
        return True

    handler.addFilter(_remember)
    logger = logging.getLogger("acceptance")
    old_propagate = logger.propagate
    logger.propagate = False
    logger.addHandler(handler)
    try:
        with capsys.disabled():
            try:
                raise RuntimeError("acceptance test error")
            except RuntimeError:
                logger.exception(message)
            handler.flush()
    finally:
        logger.removeHandler(handler)
        logger.propagate = old_propagate

    assert len(seen) == 1
    line = formatter.format(seen[0])
    assert message in line
    assert "stack_trace" in line
    assert ERROR_EVENT_TYPE in line
    print(f"ACCEPTANCE_ERROR_MARKER={message}")
