"""The acceptance `fetch` rides out a dropped connection but never hides an HTTP status.

A reset or timeout on staging used to fail the whole acceptance run, and each one cost a
bug issue and a fix cycle (follow-ups 416 and 418).
"""

import http.client
import io
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from email.message import Message
from pathlib import Path
from typing import Any

import pytest

from tests.acceptance import fetching
from tests.acceptance.fetching import make_fetch

API = "https://api.example"


class FakeResponse(io.BytesIO):
    def __init__(self, status: int, body: bytes) -> None:
        super().__init__(body)
        self.status = status
        self.headers = Message()
        self.headers["Content-Type"] = "application/json"


def http_error(status: int) -> urllib.error.HTTPError:
    headers = Message()
    return urllib.error.HTTPError(API, status, "boom", headers, io.BytesIO(b'{"code": "x"}'))


Outcome = Callable[[], Any]


@pytest.fixture
def opened(monkeypatch: pytest.MonkeyPatch) -> Callable[..., list[urllib.request.Request]]:
    """Make each `opener.open` play the next outcome; return the requests it was given."""

    def install(*outcomes: Outcome) -> list[urllib.request.Request]:
        seen: list[urllib.request.Request] = []
        queue = list(outcomes)

        class Opener:
            def open(self, req: urllib.request.Request, timeout: float) -> Any:
                seen.append(req)
                return queue.pop(0)()

        monkeypatch.setattr(urllib.request, "build_opener", lambda *a: Opener())
        return seen

    monkeypatch.setattr(time, "sleep", lambda s: None)
    return install


def ok() -> FakeResponse:
    return FakeResponse(200, b'{"status": "ok"}')


def raise_(err: BaseException) -> Outcome:
    def outcome() -> Any:
        raise err

    return outcome


@pytest.mark.parametrize(
    "err",
    [
        urllib.error.URLError(ConnectionResetError("reset by peer")),
        TimeoutError("timed out"),
        ConnectionResetError("reset by peer"),
    ],
)
def test_get_retries_a_dropped_connection_and_then_succeeds(
    opened: Callable[..., list[urllib.request.Request]], err: BaseException
) -> None:
    seen = opened(raise_(err), ok)
    resp = make_fetch(API)("/health")
    assert (resp.status, resp.body) == (200, {"status": "ok"})
    assert len(seen) == 2


class CutResponse(FakeResponse):
    """Headers arrive, then the connection is cut partway through the body."""

    def read(self, size: int | None = -1) -> bytes:
        raise http.client.IncompleteRead(b'{"sta', 10)


def test_get_retries_a_body_cut_off_mid_read(
    opened: Callable[..., list[urllib.request.Request]],
) -> None:
    seen = opened(lambda: CutResponse(200, b""), ok)
    resp = make_fetch(API)("/health")
    assert (resp.status, resp.body) == (200, {"status": "ok"})
    assert len(seen) == 2


def test_a_write_cut_off_mid_read_is_not_sent_again(
    opened: Callable[..., list[urllib.request.Request]],
) -> None:
    # The server answered, so the write was applied; sending it again would apply it twice.
    seen = opened(lambda: CutResponse(201, b""), ok)
    with pytest.raises(http.client.IncompleteRead):
        make_fetch(API)("/api/v1/sync", method="POST")
    assert len(seen) == 1


def test_a_500_comes_back_at_once_without_a_retry(
    opened: Callable[..., list[urllib.request.Request]],
) -> None:
    seen = opened(raise_(http_error(500)), ok)
    resp = make_fetch(API)("/api/v1/summary")
    assert (resp.status, resp.body) == (500, {"code": "x"})
    assert len(seen) == 1


def test_gives_up_after_the_last_attempt(
    opened: Callable[..., list[urllib.request.Request]],
) -> None:
    attempts = [raise_(TimeoutError(f"timed out {n}")) for n in range(fetching.FETCH_ATTEMPTS)]
    seen = opened(*attempts, ok)
    with pytest.raises(TimeoutError, match=f"timed out {fetching.FETCH_ATTEMPTS - 1}"):
        make_fetch(API)("/health")
    assert len(seen) == fetching.FETCH_ATTEMPTS


@pytest.mark.parametrize(
    "kwargs",
    [
        {"json_body": {"refresh": "r"}},
        {"method": "POST"},
        {"method": "PATCH", "json_body": {"kind": "spend"}},
        {"method": "PUT", "json_body": {"limits": {}}},
    ],
)
def test_a_write_is_sent_once_and_the_error_raised(
    opened: Callable[..., list[urllib.request.Request]], kwargs: dict[str, Any]
) -> None:
    # The first attempt may have reached the server, so a second could apply it twice.
    seen = opened(raise_(TimeoutError("timed out")), ok)
    with pytest.raises(TimeoutError):
        make_fetch(API)("/api/v1/sync", **kwargs)
    assert len(seen) == 1


def test_a_write_the_test_marks_safe_is_retried(
    opened: Callable[..., list[urllib.request.Request]],
) -> None:
    seen = opened(raise_(TimeoutError("timed out")), ok)
    resp = make_fetch(API)("/api/v1/budgets", method="PUT", json_body={}, retry_safe=True)
    assert resp.status == 200
    assert [r.get_method() for r in seen] == ["PUT", "PUT"]


def test_the_client_loads_without_the_acceptance_conftest() -> None:
    # The conftest brings in Django and the acceptance fixtures; these tests need neither.
    # A fresh interpreter, because other unit tests in this worker do import the conftest.
    probe = (
        "import sys, tests.test_acceptance_fetch; "
        "print(sorted(m for m in ('tests.acceptance.conftest', 'django') if m in sys.modules))"
    )
    out = subprocess.run(  # noqa: S603  # our own interpreter and a fixed script
        [sys.executable, "-c", probe],
        capture_output=True,
        text=True,
        check=True,
        cwd=Path(__file__).resolve().parents[1],  # the repo root, where `tests` imports from
    ).stdout
    assert out.strip() == "[]"
