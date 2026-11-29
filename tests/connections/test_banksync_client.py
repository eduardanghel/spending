import json
from collections.abc import Callable
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest

from connections.connectors.banksync import (
    BankSyncClient,
    NoBalance,
    RestartPagination,
    _jsonable,
    make_http_client,
)
from connections.connectors.base import ConnectorError, SkipAccount

FIXTURES = Path(__file__).parents[1] / "fixtures" / "banksync"
OK = {"success": True, "data": []}
KEY = "test-key-not-real"


class Fake:
    """A fake clock whose sleep advances it, so tests never wait."""

    def __init__(self) -> None:
        self.now: float = 1000
        self.sleeps: list[float] = []

    def clock(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def make(
    handler: Callable[[httpx.Request], httpx.Response], rpm: int = 10, **kw: Any
) -> tuple[BankSyncClient, Fake, list[httpx.Request]]:
    seen: list[httpx.Request] = []

    def record(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return handler(request)

    fake = Fake()
    http = httpx.Client(base_url=BankSyncClient.BASE_URL, transport=httpx.MockTransport(record))
    client = BankSyncClient(
        http, KEY, requests_per_minute=rpm, clock=fake.clock, sleep=fake.sleep, **kw
    )
    return client, fake, seen


def reply(status: int, body: Any = None, headers: dict[str, str] | None = None) -> httpx.Response:
    return httpx.Response(status, json=OK if body is None else body, headers=headers)


WRITE_PATHS = [
    "/v1/banks/connections/start",
    "/v1/banks/connections/complete",
    "/v1/banks/b1/reauth",
    "/v1/banks/b1",
    "/v1/feeds",
    "/v1/tables",
    "/v1/automations",
    "/v1/api-keys",
    "/v1/banks/b1/accounts/a1",
    "/v1/banks/b1/accounts/a1/transactions/extra",
    "/v1/banks/../accounts",
    "/v1/banks/b1/../accounts/a1/balances",
    "/v1/banks/b1/accounts/a1/balances?x=1",
    "/v1/banks/b1/accounts/a1/balances#frag",
    "/v1/banks/b%2F1/accounts",
    "/v1/banks//accounts",
    "https://evil.example/v1/whoami",
    "v1/whoami",
]


@pytest.mark.parametrize("path", WRITE_PATHS)
def test_only_allowed_get_paths(path: str) -> None:
    client, _, seen = make(lambda r: reply(200))
    with pytest.raises(ValueError):
        client.get(path)
    assert seen == []


@pytest.mark.parametrize(
    "path",
    [
        "/v1/whoami",
        "/v1/banks",
        "/v1/banks/b-1/accounts",
        "/v1/banks/b_1/accounts/a_1/transactions",
        "/v1/banks/b1/accounts/a1/balances",
    ],
)
def test_allowed_paths_send_get_with_key_only(path: str) -> None:
    client, _, seen = make(lambda r: reply(200))
    client.get(path, {"from": "2026-01-01"})
    assert [r.method for r in seen] == ["GET"]
    assert seen[0].headers["X-API-Key"] == KEY
    assert seen[0].url.params["from"] == "2026-01-01"


def test_requests_are_spaced() -> None:
    client, fake, seen = make(lambda r: reply(200), rpm=10)
    client.get("/v1/whoami")
    assert fake.sleeps == []
    client.get("/v1/whoami")
    assert fake.sleeps == [pytest.approx(6.6)]
    fake.now += 100
    client.get("/v1/whoami")
    assert len(fake.sleeps) == 1
    assert len(seen) == 3


def test_429_waits_retry_after_then_succeeds() -> None:
    answers = iter([reply(429, {}, {"Retry-After": "7"}), reply(200)])
    client, fake, seen = make(lambda r: next(answers))
    assert client.get("/v1/banks").body == OK
    assert 7 in fake.sleeps
    assert len(seen) == 2


def test_429_retry_after_is_capped_and_defaults() -> None:
    answers = iter([reply(429, {}, {"Retry-After": "9999"}), reply(429, {}, {}), reply(200)])
    client, fake, _ = make(lambda r: next(answers))
    client.get("/v1/banks")
    assert 120 in fake.sleeps
    assert 60 in fake.sleeps


def test_429_three_times_is_rate_limited() -> None:
    client, _, seen = make(lambda r: reply(429, {}, {"Retry-After": "1"}))
    with pytest.raises(ConnectorError) as err:
        client.get("/v1/banks")
    assert err.value.code == "rate_limited"
    assert err.value.status == 429
    assert len(seen) == 4  # first try plus three retries


def err_body(**kw: Any) -> dict[str, Any]:
    return {"success": False, "error": "x", "referenceId": "ref_123", **kw}


def code_of(exc: BaseException) -> str:
    assert isinstance(exc, ConnectorError)
    return exc.code


@pytest.mark.parametrize(
    ("status", "body", "expected"),
    [
        (401, err_body(), ("code", "auth_failed")),
        (403, err_body(), ("code", "auth_failed")),
        (409, err_body(recovery={"action": "reconnect"}), ("code", "reauth_required")),
        (409, err_body(code="reauth_required"), ("code", "reauth_required")),
        (409, err_body(), ("code", "bad_response")),
        (423, err_body(), ("code", "provider_restricted")),
        (425, err_body(), ("type", SkipAccount)),
        (501, err_body(), ("type", NoBalance)),
        (400, err_body(), ("code", "bad_response")),
        (404, err_body(), ("code", "bad_response")),
        (500, err_body(), ("code", "provider_unavailable")),
        (502, err_body(), ("code", "provider_unavailable")),
        (503, err_body(), ("code", "provider_unavailable")),
        (200, {"success": False}, ("code", "bad_response")),
        (200, [1, 2], ("code", "bad_response")),
        (200, {"data": []}, ("code", "bad_response")),
    ],
)
def test_status_mapping(status: int, body: Any, expected: tuple[str, Any]) -> None:
    client, _, _ = make(lambda r: reply(status, body))
    with pytest.raises(Exception) as err:
        client.get("/v1/banks/b1/accounts/a1/balances")
    kind, want = expected
    if kind == "code":
        assert code_of(err.value) == want
        assert err.value.status == status  # type: ignore[attr-defined]
    else:
        assert type(err.value) is want
    if status in (401, 403, 423, 500) and kind == "code":
        assert err.value.reference == "ref_123"  # type: ignore[attr-defined]


TRANSACTIONS = "/v1/banks/b1/accounts/a1/transactions"


def test_nested_reauth_code_on_a_409_needs_a_reconnect() -> None:
    # BankSync may put its code inside an `error` object, with no recovery hint at all.
    body = json.loads((FIXTURES / "error_409_reauth_nested.json").read_text())
    client, _, _ = make(lambda r: reply(409, body))
    for path in ("/v1/banks", TRANSACTIONS, "/v1/banks/b1/accounts/a1/balances"):
        with pytest.raises(ConnectorError) as err:
            client.get(path)
        assert (err.value.code, err.value.status) == ("reauth_required", 409)
        assert err.value.provider_code == "reauth_required"
        assert err.value.reference == "ref_reauth_2"


def test_nested_code_that_is_not_reauth_stays_a_bad_response() -> None:
    body = {"success": False, "error": {"code": "conflict", "referenceId": "ref_9"}}
    client, _, _ = make(lambda r: reply(409, body))
    with pytest.raises(ConnectorError) as err:
        client.get(TRANSACTIONS)
    assert (err.value.code, err.value.status) == ("bad_response", 409)


ALL_PATHS = (
    "/v1/banks",
    "/v1/banks/b1/accounts",
    TRANSACTIONS,
    "/v1/banks/b1/accounts/a1/balances",
)


def fixture(name: str) -> Any:
    return json.loads((FIXTURES / f"{name}.json").read_text())


@pytest.mark.parametrize(
    ("name", "provider_code", "reference"),
    [
        # A top-level reauth code wins even when the nested code says something else.
        ("error_409_reauth_toplevel_code", "consent_conflict", "ref_reauth_3"),
        # A reconnect hint inside the `error` object counts as much as one at the top.
        ("error_409_reconnect_nested", "consent_expired", "ref_reauth_4"),
        # The levels disagree: a nested reconnect beats a top-level restart_pagination,
        # because restarting the cursor cannot fix a lapsed consent.
        ("error_409_levels_disagree", "consent_expired", "ref_reauth_5"),
    ],
)
def test_reauth_signal_at_either_level_of_a_409_needs_a_reconnect(
    name: str, provider_code: str, reference: str
) -> None:
    client, _, _ = make(lambda r: reply(409, fixture(name)))
    for path in ALL_PATHS:
        with pytest.raises(ConnectorError) as err:
            client.get(path)
        assert (err.value.code, err.value.status) == ("reauth_required", 409)
        # The stored code stays the sanitised one `_error_ids` picks, nested first.
        assert err.value.provider_code == provider_code
        assert err.value.reference == reference


@pytest.mark.parametrize(
    "body",
    [
        # Top-level reconnect, nested restart: reconnect still wins.
        {
            "success": False,
            "recovery": {"action": "reconnect"},
            "error": {"code": "x", "recovery": {"action": "restart_pagination"}},
        },
        # Nested reauth code, top-level restart: reauth still wins.
        {
            "success": False,
            "recovery": {"action": "restart_pagination"},
            "error": {"code": "reauth_required"},
        },
        # Top-level reauth code, nested restart: reauth still wins.
        {
            "success": False,
            "code": "reauth_required",
            "error": {"code": "x", "recovery": {"action": "restart_pagination"}},
        },
    ],
)
def test_reauth_beats_restart_pagination_whichever_level_holds_it(body: Any) -> None:
    client, _, _ = make(lambda r: reply(409, body))
    with pytest.raises(ConnectorError) as err:
        client.get(TRANSACTIONS)
    assert (err.value.code, err.value.status) == ("reauth_required", 409)


def test_nested_restart_pagination_restarts_only_on_transactions() -> None:
    body = fixture("error_409_restart_nested")
    client, _, _ = make(lambda r: reply(409, body))
    with pytest.raises(RestartPagination):
        client.get(TRANSACTIONS)
    for path in ("/v1/banks", "/v1/banks/b1/accounts", "/v1/banks/b1/accounts/a1/balances"):
        with pytest.raises(ConnectorError) as err:
            client.get(path)
        assert (err.value.code, err.value.status) == ("bad_response", 409)
        assert err.value.provider_code == "pagination_restart"
        assert err.value.reference == "ref_restart_2"


@pytest.mark.parametrize(
    "body",
    [
        fixture("error_409_no_signal"),
        # Malformed recovery objects at either level are no signal at all.
        {"success": False, "recovery": "reconnect", "error": {"recovery": ["reconnect"]}},
        {"success": False, "recovery": {"action": None}, "error": {"recovery": {}}},
        # A reauth code that is not a string, or only near-matches, is not a reauth.
        {"success": False, "code": ["reauth_required"], "error": {"code": "conflict"}},
        {"success": False, "code": "REAUTH_REQUIRED", "error": {"code": "reauth_required_x"}},
        # A reconnect action under some other key is not a recovery hint.
        {"success": False, "details": {"recovery": {"action": "reconnect"}}},
    ],
)
def test_409_with_no_reauth_or_restart_signal_is_a_bad_response(body: Any) -> None:
    client, _, _ = make(lambda r: reply(409, body))
    for path in ALL_PATHS:
        with pytest.raises(ConnectorError) as err:
            client.get(path)
        assert (err.value.code, err.value.status) == ("bad_response", 409)


def test_restart_pagination_only_means_something_on_transactions() -> None:
    body = err_body(recovery={"action": "restart_pagination"})
    client, _, _ = make(lambda r: reply(409, body))
    with pytest.raises(RestartPagination):
        client.get(TRANSACTIONS)
    for path in ("/v1/banks", "/v1/banks/b1/accounts", "/v1/banks/b1/accounts/a1/balances"):
        with pytest.raises(ConnectorError) as err:
            client.get(path)
        assert (err.value.code, err.value.status) == ("bad_response", 409)


def test_425_skips_an_account_but_is_not_ready_for_a_whole_bank() -> None:
    client, _, _ = make(lambda r: reply(425, err_body()))
    for path in (TRANSACTIONS, "/v1/banks/b1/accounts/a1/balances"):
        with pytest.raises(SkipAccount):
            client.get(path)
    for path in ("/v1/banks", "/v1/banks/b1/accounts", "/v1/whoami"):
        with pytest.raises(ConnectorError) as err:
            client.get(path)
        assert (err.value.code, err.value.status) == ("not_ready", 425)


def test_501_means_no_balance_only_on_balances() -> None:
    client, _, _ = make(lambda r: reply(501, err_body()))
    with pytest.raises(NoBalance):
        client.get("/v1/banks/b1/accounts/a1/balances")
    for path in ("/v1/banks", "/v1/banks/b1/accounts", TRANSACTIONS):
        with pytest.raises(ConnectorError) as err:
            client.get(path)
        assert (err.value.code, err.value.status) == ("bad_response", 501)


def test_non_json_2xx_is_bad_response() -> None:
    client, _, _ = make(lambda r: httpx.Response(200, text="<html>nope</html>"))
    with pytest.raises(ConnectorError) as err:
        client.get("/v1/whoami")
    assert err.value.code == "bad_response"


def test_non_json_error_body_still_maps() -> None:
    client, _, _ = make(lambda r: httpx.Response(409, text="not json"))
    with pytest.raises(ConnectorError) as err:
        client.get("/v1/banks/b1/accounts")
    assert err.value.code == "bad_response"


@pytest.mark.parametrize("exc", [httpx.ConnectTimeout("t"), httpx.ConnectError("c")])
def test_network_errors_are_provider_unavailable(exc: Exception) -> None:
    def boom(request: httpx.Request) -> httpx.Response:
        raise exc

    client, _, _ = make(boom)
    with pytest.raises(ConnectorError) as err:
        client.get("/v1/banks")
    assert err.value.code == "provider_unavailable"


def test_amounts_parsed_as_decimal_then_stored_as_exact_strings() -> None:
    text = '{"success": true, "data": [{"amount": 19.99, "small": 0.1, "n": 3, "s": "x"}]}'
    client, _, _ = make(lambda r: httpx.Response(200, text=text))
    row = client.get("/v1/banks").body["data"][0]
    assert row == {"amount": "19.99", "small": "0.1", "n": 3, "s": "x"}
    json.dumps(row)  # JSON-safe


def test_jsonable_recurses() -> None:
    assert _jsonable({"a": [Decimal("1.50"), {"b": Decimal("0.1")}], "c": 1}) == {
        "a": ["1.50", {"b": "0.1"}],
        "c": 1,
    }


def test_cache_and_age_headers() -> None:
    client, _, _ = make(lambda r: reply(200, headers={"X-BankSync-Cache": "hit", "Age": "42"}))
    resp = client.get("/v1/banks")
    assert (resp.cache, resp.age) == ("hit", 42)
    client, _, _ = make(lambda r: reply(200))
    resp = client.get("/v1/banks")
    assert (resp.cache, resp.age) == ("", None)


@pytest.mark.parametrize("age", ["\u0663", "\u0661\u0662", "4\u0663", "\u00b2", "-1", "1.5", " 7"])
def test_age_header_must_be_ascii_digits(age: str) -> None:
    client, _, _ = make(lambda r: reply(200, headers={"Age": age.encode("utf-8")}))  # type: ignore[dict-item]
    assert client.get("/v1/banks").age is None


@pytest.mark.parametrize("status", [400, 401, 409, 423, 500])
def test_error_message_has_no_body(status: int) -> None:
    body = err_body(
        error="CANARY",
        code="CANARY" * 20,
        referenceId="CANARY CANARY/..",
        details={"x": "CANARY"},
    )
    client, _, _ = make(lambda r: reply(status, body))
    with pytest.raises(Exception) as err:
        client.get("/v1/banks")
    assert "CANARY" not in str(err.value)
    assert "CANARY" not in repr(err.value)
    assert "CANARY" not in getattr(err.value, "reference", "")


def test_error_reference_and_code_in_message() -> None:
    client, _, _ = make(lambda r: reply(401, err_body(code="bad_key")))
    with pytest.raises(ConnectorError) as err:
        client.get("/v1/banks")
    assert "401" in str(err.value)
    assert "ref_123" in str(err.value)


def test_make_http_client() -> None:
    http = make_http_client()
    assert str(http.base_url).rstrip("/") == "https://api.banksync.io"
    assert http.timeout == httpx.Timeout(30, connect=10)


def test_settings_defaults() -> None:
    from django.conf import settings

    from connections.secrets import validate_ref

    assert settings.BANKSYNC_REQUESTS_PER_MINUTE == 8
    validate_ref(settings.BANKSYNC_SECRET_REF, settings.GCP_PROJECT)


def test_error_code_and_reference_kept() -> None:
    body = {"success": False, "error": {"code": "SCOPE_MISSING", "referenceId": "ref-9"}}
    client, _, _ = make(lambda r: reply(403, body))
    with pytest.raises(ConnectorError) as err:
        client.get("/v1/banks")
    assert "SCOPE_MISSING" in str(err.value)
    assert "ref-9" in str(err.value)
    assert err.value.provider_code == "SCOPE_MISSING"


def test_top_level_error_code_is_shown() -> None:
    client, _, _ = make(lambda r: reply(401, err_body(code="bad_key")))
    with pytest.raises(ConnectorError) as err:
        client.get("/v1/banks")
    assert str(err.value) == "auth_failed <bad_key> (status 401, ref ref_123)"


def test_unsafe_characters_are_dropped_from_error_code() -> None:
    client, _, _ = make(lambda r: reply(403, err_body(code="a b<c>")))
    with pytest.raises(ConnectorError) as err:
        client.get("/v1/banks")
    assert err.value.provider_code == "abc"


def test_connector_error_pickles() -> None:
    import pickle

    original = ConnectorError("auth_failed", status=403, reference="r1", provider_code="X")
    copy = pickle.loads(pickle.dumps(original))  # noqa: S301 - our own exception
    assert (copy.code, copy.status, copy.reference, copy.provider_code) == (
        "auth_failed",
        403,
        "r1",
        "X",
    )
    assert str(copy) == str(original)


def test_final_429_body_is_parsed_once(monkeypatch: pytest.MonkeyPatch) -> None:
    from connections.connectors import banksync

    calls = 0
    real = banksync._parse

    def counting(text: str) -> Any:
        nonlocal calls
        calls += 1
        return real(text)

    monkeypatch.setattr(banksync, "_parse", counting)
    client, _, _ = make(lambda r: reply(429, err_body(code="slow"), {"Retry-After": "1"}))
    with pytest.raises(ConnectorError) as err:
        client.get("/v1/banks")
    assert err.value.provider_code == "slow"
    assert calls == 1
