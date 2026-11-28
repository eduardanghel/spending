import io
import json
import logging
import os
import secrets
import sys
from typing import TextIO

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


class _Recorder(io.TextIOBase):
    """Writes through to a stream and keeps a copy of exactly what was written."""

    def __init__(self, stream: TextIO) -> None:
        self.stream = stream
        self.written = io.StringIO()

    def write(self, text: str) -> int:
        self.written.write(text)
        return self.stream.write(text)

    def flush(self) -> None:
        self.stream.flush()


def test_error_event_is_logged(django_settings: None, capsys: pytest.CaptureFixture[str]) -> None:
    message = f"acceptance-error-{os.environ['APP_VERSION']}"
    formatter = _root_json_formatter()
    # Pytest captures stdout, and the deployed root handler holds the capture buffer.
    # Log with capture suspended, to the real stdout, so the line reaches Cloud Logging
    # once at log time and not again in the -rA reprint. Pytest's -q progress dots
    # share that stdout and leave the line open, and Cloud Logging only parses a line
    # that is pure JSON, so end the open line first.
    assert sys.__stdout__ is not None
    out = _Recorder(sys.__stdout__)
    handler = logging.StreamHandler(out)
    handler.setFormatter(formatter)
    logger = logging.getLogger("acceptance")
    old_propagate = logger.propagate
    logger.propagate = False
    logger.addHandler(handler)
    try:
        with capsys.disabled():
            out.write("\n")
            try:
                raise RuntimeError("acceptance test error")
            except RuntimeError:
                logger.exception(message)
            out.flush()
    finally:
        logger.removeHandler(handler)
        logger.propagate = old_propagate

    # Check the bytes that went to stdout: a fresh line holding one JSON object.
    written = out.written.getvalue()
    assert written.startswith("\n{"), written
    assert written.endswith("}\n"), written
    lines = written.splitlines()
    assert len(lines) == 2, lines
    payload = json.loads(lines[1])
    assert payload["severity"] == "ERROR"
    assert payload["message"] == message
    assert "RuntimeError: acceptance test error" in payload["stack_trace"]
    assert payload["@type"] == ERROR_EVENT_TYPE
    assert payload["serviceContext"]["version"] == os.environ["APP_VERSION"]
    print(f"ACCEPTANCE_ERROR_MARKER={message}")
