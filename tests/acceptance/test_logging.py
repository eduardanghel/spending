import json
import logging
import os
import secrets

import pytest

from spending.logging import ERROR_EVENT_TYPE
from tests.acceptance.conftest import Fetch, logging_to_real_stdout, root_json_formatter


def test_deployed_logging_is_json(django_settings: None) -> None:
    formatter = root_json_formatter()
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
    with logging_to_real_stdout("acceptance", capsys) as (logger, out):
        try:
            raise RuntimeError("acceptance test error")
        except RuntimeError:
            logger.exception(message)

    # Check the bytes that went to stdout: a fresh line holding one JSON object.
    written = out.written.getvalue()
    assert written.startswith("\n{"), written
    assert written.endswith("}\n"), written
    lines = written.splitlines()
    assert len(lines) == 2, lines
    payload = json.loads(lines[1])
    assert payload["severity"] == "ERROR"
    assert payload["message"] == message
    assert "RuntimeError: <redacted>" in payload["stack_trace"]
    assert payload["@type"] == ERROR_EVENT_TYPE
    assert payload["serviceContext"]["version"] == os.environ["APP_VERSION"]
    print(f"ACCEPTANCE_ERROR_MARKER={message}")
