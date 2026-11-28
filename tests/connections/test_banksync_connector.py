import json
from collections.abc import Callable
from datetime import date
from pathlib import Path
from typing import Any

import httpx
import pytest

from connections.connectors.banksync import BankSyncClient, BankSyncConnector
from connections.connectors.base import ConnectorError, RawPayload, SkipAccount

FIXTURES = Path(__file__).parents[1] / "fixtures" / "banksync"


def fx(name: str) -> dict[str, Any]:
    data: dict[str, Any] = json.loads((FIXTURES / f"{name}.json").read_text())
    return data


def connector(
    handler: Callable[[httpx.Request], httpx.Response],
) -> tuple[BankSyncConnector, list[httpx.Request]]:
    seen: list[httpx.Request] = []

    def record(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return handler(request)

    http = httpx.Client(base_url=BankSyncClient.BASE_URL, transport=httpx.MockTransport(record))
    client = BankSyncClient(
        http, "k", requests_per_minute=600, clock=lambda: 0.0, sleep=lambda s: None
    )
    return BankSyncConnector(client, "bank_001"), seen


def paged(request: httpx.Request) -> httpx.Response:
    cursor = request.url.params.get("cursor")
    if cursor is None:
        headers = {"X-BankSync-Cache": "hit", "Age": "30"}
        return httpx.Response(200, json=fx("transactions_page1"), headers=headers)
    assert cursor == "cur_abc123"
    return httpx.Response(200, json=fx("transactions_page2"), headers={"X-BankSync-Cache": "miss"})


SINCE, UNTIL = date(2026, 11, 14), date(2026, 11, 28)


def test_window_follows_cursor_into_one_envelope() -> None:
    conn, seen = connector(paged)
    raw = conn.fetch_transactions("acc_001", SINCE, UNTIL)
    assert raw.kind == "transactions"
    assert raw.account_external_id == "acc_001"
    p = raw.payload
    assert (p["source"], p["bank_id"], p["account_id"]) == ("banksync", "bank_001", "acc_001")
    assert (p["from"], p["to"]) == ("2026-11-14", "2026-11-28")
    assert [len(page) for page in p["pages"]] == [2, 1]
    assert p["cache"] == ["hit", "miss"]
    assert p["age"] == [30, None]
    assert len(p["content_hash"]) == 64
    assert len(seen) == 2
    assert all(r.method == "GET" for r in seen)
    for r in seen:
        assert r.url.params["from"] == "2026-11-14"
        assert r.url.params["to"] == "2026-11-28"
    assert "cursor" not in seen[0].url.params
    assert seen[1].url.params["cursor"] == "cur_abc123"
    # Decimals are stored as exact strings, so the payload is JSON-safe.
    assert p["pages"][0][0]["amount"] == "-3.5"
    json.dumps(p)


def test_empty_window() -> None:
    conn, _ = connector(lambda r: httpx.Response(200, json=fx("transactions_empty")))
    assert conn.fetch_transactions("acc_001", SINCE, UNTIL).payload["pages"] == [[]]


def test_restart_pagination_once_then_succeeds() -> None:
    calls: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        cursor = request.url.params.get("cursor")
        calls.append(cursor)
        if cursor is not None and calls.count(None) == 1:
            return httpx.Response(409, json=fx("error_409_restart"))
        return paged(request)

    conn, _ = connector(handler)
    p = conn.fetch_transactions("acc_001", SINCE, UNTIL).payload
    assert calls == [None, "cur_abc123", None, "cur_abc123"]
    assert [len(page) for page in p["pages"]] == [2, 1]  # nothing from the failed attempt


def test_restart_pagination_once_then_fails() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.params.get("cursor"):
            return httpx.Response(409, json=fx("error_409_restart"))
        return paged(request)

    conn, seen = connector(handler)
    with pytest.raises(ConnectorError) as exc:
        conn.fetch_transactions("acc_001", SINCE, UNTIL)
    assert exc.value.code == "pagination_failed"
    assert len(seen) == 4


def test_missing_cursor_with_has_more_is_bad_response() -> None:
    page = fx("transactions_page1")
    page["meta"]["cursor"] = None
    conn, seen = connector(lambda r: httpx.Response(200, json=page))
    with pytest.raises(ConnectorError) as exc:
        conn.fetch_transactions("acc_001", SINCE, UNTIL)
    assert exc.value.code == "bad_response"
    assert len(seen) == 1


def test_repeated_cursor_is_bad_response() -> None:
    conn, seen = connector(lambda r: httpx.Response(200, json=fx("transactions_page1")))
    with pytest.raises(ConnectorError) as exc:
        conn.fetch_transactions("acc_001", SINCE, UNTIL)
    assert exc.value.code == "bad_response"
    assert len(seen) == 2


def test_missing_meta_or_data_is_bad_response() -> None:
    conn, _ = connector(lambda r: httpx.Response(200, json={"success": True}))
    with pytest.raises(ConnectorError) as exc:
        conn.fetch_transactions("acc_001", SINCE, UNTIL)
    assert exc.value.code == "bad_response"


def read(
    headers: dict[str, str], mutate: Callable[[dict[str, Any]], None] | None = None
) -> RawPayload:
    body = fx("transactions_page2")
    if mutate:
        mutate(body)
    conn, _ = connector(lambda r: httpx.Response(200, json=body, headers=headers))
    return conn.fetch_transactions("acc_001", SINCE, UNTIL)


def test_content_hash_ignores_cache_headers() -> None:
    a = read({"X-BankSync-Cache": "hit", "Age": "100"})
    b = read({"X-BankSync-Cache": "miss", "Age": "0"})
    assert a.payload["cache"] != b.payload["cache"]
    assert a.payload["content_hash"] == b.payload["content_hash"]
    changed = read({}, lambda body: body["data"][0].update(amount=-99.0))
    assert changed.payload["content_hash"] != a.payload["content_hash"]


def test_501_balance_is_none() -> None:
    conn, _ = connector(lambda r: httpx.Response(501, json={"success": False}))
    assert conn.fetch_balance("acc_001") is None


def test_balance_envelope() -> None:
    conn, seen = connector(
        lambda r: httpx.Response(
            200, json=fx("balances"), headers={"X-BankSync-Cache": "hit", "Age": "5"}
        )
    )
    raw = conn.fetch_balance("acc_001")
    assert raw is not None
    assert (raw.kind, raw.account_external_id) == ("balances", "acc_001")
    p = raw.payload
    assert (p["source"], p["bank_id"], p["account_id"]) == ("banksync", "bank_001", "acc_001")
    assert p["body"]["amount"] == "1250.55"
    assert p["cache"] == ["hit"]
    assert p["age"] == [5]
    assert len(p["content_hash"]) == 64
    assert seen[0].url.path == "/v1/banks/bank_001/accounts/acc_001/balances"


def test_list_accounts_strips_account_number() -> None:
    conn, seen = connector(lambda r: httpx.Response(200, json=fx("accounts")))
    raw, infos = conn.list_accounts()
    assert raw.kind == "accounts"
    assert raw.account_external_id == ""
    assert (raw.payload["source"], raw.payload["bank_id"]) == ("banksync", "bank_001")
    assert "accountNumber" not in json.dumps(raw.payload)
    assert "00000000" not in json.dumps(raw.payload)
    assert [i.external_id for i in infos] == ["acc_001", "acc_002"]
    assert seen[0].url.path == "/v1/banks/bank_001/accounts"
    # The fixture itself is untouched by the stripping.
    assert "accountNumber" in fx("accounts")["data"][0]


def test_425_on_the_account_list_is_not_ready_for_the_whole_bank() -> None:
    conn, _ = connector(lambda r: httpx.Response(425, json={"success": False}))
    with pytest.raises(ConnectorError) as err:
        conn.list_accounts()
    assert (err.value.code, err.value.status) == ("not_ready", 425)


def test_425_on_a_window_skips_the_account() -> None:
    conn, _ = connector(lambda r: httpx.Response(425, json={"success": False}))
    with pytest.raises(SkipAccount):
        conn.fetch_transactions("acc_001", date(2026, 1, 1), date(2026, 1, 31))
