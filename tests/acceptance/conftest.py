import io
import json
import logging
import os
import sys
import urllib.error
import urllib.request
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, TextIO

import pytest
from django.db.backends.base.base import BaseDatabaseWrapper

from spending.logging import JsonFormatter


@dataclass(frozen=True)
class Response:
    status: int
    headers: dict[str, str]
    body: Any  # parsed JSON, or text when the body isn't JSON


Get = Callable[[str], tuple[int, Any]]
Fetch = Callable[..., Response]


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


def require_env(name: str) -> str:
    """Return an env var; if unset, fail on staging or prod and skip elsewhere."""
    value = os.environ.get(name, "")
    if not value:
        if os.environ.get("ENVIRONMENT") in ("staging", "prod"):
            pytest.fail(f"{name} is not set on {os.environ['ENVIRONMENT']}; cannot check")
        pytest.skip(f"no {name}; run against a database to check")
    return value


@pytest.fixture(scope="session")
def api_url() -> str:
    url = os.environ.get("API_URL", "")
    if not url:
        pytest.fail("API_URL is not set; acceptance tests run against a deployed environment")
    return url.rstrip("/")


@pytest.fixture(scope="session")
def fetch(api_url: str) -> Fetch:
    """GET a URL or path on the deployed API. 4xx and 5xx are returned, not raised."""

    def _fetch(
        url_or_path: str,
        *,
        headers: dict[str, str] | None = None,
        follow_redirects: bool = True,
    ) -> Response:
        url = url_or_path if "://" in url_or_path else api_url + url_or_path
        req = urllib.request.Request(  # noqa: S310
            url, headers={"Accept": "application/json", **(headers or {})}
        )
        opener = urllib.request.build_opener(*([] if follow_redirects else [_NoRedirect]))
        try:
            resp = opener.open(req, timeout=30)
        except urllib.error.HTTPError as err:
            resp = err
        with resp:
            text = resp.read().decode()
            try:
                body: Any = json.loads(text)
            except json.JSONDecodeError:
                body = text
            return Response(resp.status, dict(resp.headers.items()), body)

    return _fetch


@pytest.fixture(scope="session")
def get(fetch: Fetch) -> Get:
    """GET a path on the deployed API and return (status, parsed JSON or text)."""

    def _get(path: str) -> tuple[int, Any]:
        resp = fetch(path)
        return resp.status, resp.body

    return _get


@pytest.fixture(scope="session")
def django_settings() -> None:
    """Configure Django the way the deployed workload does."""
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "spending.settings")
    import django

    django.setup()


@pytest.fixture(scope="session")
def db_connection(django_settings: None) -> Iterator[BaseDatabaseWrapper]:
    """The Django database connection for the deployed environment.

    On staging or prod a missing database fails: a silent skip would mark the
    criterion as passing with no evidence. Elsewhere it skips. Tests using it
    only read, or delete what they write.
    """
    if not os.environ.get("DATABASE_URL"):
        require_env("DATABASE_URL")
    from django.db import connection

    yield connection


class Recorder(io.TextIOBase):
    """Writes through to a stream and keeps a copy of exactly what was written."""

    def __init__(self, stream: TextIO) -> None:
        self.stream = stream
        self.written = io.StringIO()

    def write(self, text: str) -> int:
        self.written.write(text)
        return self.stream.write(text)

    def flush(self) -> None:
        self.stream.flush()


def root_json_formatter() -> JsonFormatter:
    for handler in logging.getLogger().handlers:
        if isinstance(handler.formatter, JsonFormatter):
            return handler.formatter
    raise AssertionError("no root handler uses JsonFormatter")


@contextmanager
def logging_to_real_stdout(
    logger_name: str, capsys: pytest.CaptureFixture[str]
) -> Iterator[tuple[logging.Logger, Recorder]]:
    """Let `logger_name` write JSON log lines to the real stdout, and record them.

    Pytest captures stdout, and the deployed root handler holds the capture buffer.
    Log with capture suspended, to the real stdout, so the line reaches Cloud Logging
    once at log time and not again in the -rA reprint. Pytest's -q progress dots
    share that stdout and leave the line open, and Cloud Logging only parses a line
    that is pure JSON, so end the open line first. The recorder then holds a leading
    newline and one JSON line per record.
    """
    assert sys.__stdout__ is not None
    out = Recorder(sys.__stdout__)
    handler = logging.StreamHandler(out)
    handler.setFormatter(root_json_formatter())
    logger = logging.getLogger(logger_name)
    old_propagate = logger.propagate
    logger.propagate = False
    logger.addHandler(handler)
    try:
        with capsys.disabled():
            out.write("\n")
            yield logger, out
            out.flush()
    finally:
        logger.removeHandler(handler)
        logger.propagate = old_propagate
