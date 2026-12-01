"""The acceptance suite's retry and read helpers fail when they should, and only then."""

from collections.abc import Callable

import pytest

from tests.acceptance import api_helpers
from tests.acceptance.api_helpers import money, read, retry
from tests.acceptance.fetching import Fetch, Response


@pytest.fixture(autouse=True)
def _no_pause(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(api_helpers, "RETRY_PAUSE_SECONDS", 0)


def flaky(failures: int) -> tuple[list[int], Callable[[], None]]:
    calls: list[int] = []

    def check() -> None:
        calls.append(len(calls))
        if len(calls) <= failures:
            raise AssertionError(f"attempt {len(calls)}")

    return calls, check


def test_retry_passes_once_a_later_attempt_does() -> None:
    calls, check = flaky(api_helpers.ATTEMPTS - 1)
    retry(check)
    assert len(calls) == api_helpers.ATTEMPTS


def test_retry_raises_the_last_failure_when_every_attempt_fails() -> None:
    calls, check = flaky(api_helpers.ATTEMPTS)
    with pytest.raises(AssertionError, match=f"attempt {api_helpers.ATTEMPTS}"):
        retry(check)
    assert len(calls) == api_helpers.ATTEMPTS


def test_retry_does_not_swallow_errors_that_are_not_failed_checks() -> None:
    calls: list[int] = []

    def broken() -> None:
        calls.append(1)
        raise KeyError("lines")

    with pytest.raises(KeyError):
        retry(broken)
    assert calls == [1]


def answering(resp: Response) -> Fetch:
    def fetch(path: str, *, headers: dict[str, str] | None = None) -> Response:
        assert headers == {"Authorization": "Bearer tok"}
        return resp

    return fetch


def test_read_returns_the_body_of_a_200() -> None:
    body = {"total": {"amount": 1200, "currency": "GBP"}}
    assert read(answering(Response(200, {}, body)), "tok", "/x") == body


def test_read_fails_on_any_other_status() -> None:
    with pytest.raises(AssertionError, match="/x got 503"):
        read(answering(Response(503, {}, {})), "tok", "/x")


def test_read_fails_on_a_float_amount_anywhere_in_the_body() -> None:
    body = {"lines": [{"spent": {"amount": 12.0, "currency": "GBP"}}]}
    with pytest.raises(AssertionError, match=r"body\.lines\[0\]\.spent\.amount"):
        read(answering(Response(200, {}, body)), "tok", "/x")


def test_money_has_the_api_shape_with_the_iso_exponent() -> None:
    assert money(-1234, "GBP") == {"amount": -1234, "currency": "GBP", "exponent": 2}
    assert money(500, "JPY") == {"amount": 500, "currency": "JPY", "exponent": 0}
    assert money(1, "KWD") == {"amount": 1, "currency": "KWD", "exponent": 3}


def test_money_refuses_a_float_amount() -> None:
    with pytest.raises(TypeError, match="int"):
        money(12.5, "GBP")  # type: ignore[arg-type]
