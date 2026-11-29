import json
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from connections.domain.banksync import (
    NormalisedTransaction,
    ParsedBalance,
    parse_balance,
    parse_window,
)
from connections.domain.statements import Rejected

CASES = json.loads(
    (Path(__file__).parents[2] / "fixtures" / "banksync" / "parse_cases.json").read_text()
)


def envelope(*pages: list[Any], **over: Any) -> dict[str, Any]:
    env: dict[str, Any] = {
        "source": "banksync",
        "bank_id": "bank_001",
        "account_id": "acc_001",
        "from": "2026-02-15",
        "to": "2026-03-01",
        "content_hash": "x",
        "pages": [list(p) for p in pages],
        "cache": [],
        "age": [],
    }
    env.update(over)
    return env


@pytest.mark.parametrize("case", CASES, ids=[c["name"] for c in CASES])
def test_parse_cases(case: dict[str, Any]) -> None:
    window = parse_window(envelope([case["row"]]))
    if "reject" in case:
        assert window.rows == []
        assert window.rejected == [Rejected(0, case["reject"])]
        return
    assert window.rejected == []
    (row,) = window.rows
    for key, want in case["expect"].items():
        got = getattr(row, key)
        assert got == (date.fromisoformat(want) if key == "booked_on" else want), key


_BY_NAME = {c["name"]: c for c in CASES}


@pytest.mark.parametrize(
    "name",
    [
        "negative_debit_disagrees_with_amount",  # amount says in, a negative debit says out
        "negative_credit_is_rejected",
        "amount_magnitude_disagrees",  # 12.30 against 12.34
    ],
)
def test_sign_disagreement_is_rejected(name: str) -> None:
    window = parse_window(envelope([_BY_NAME[name]["row"]]))
    assert window.rejected == [Rejected(0, "amount_mismatch")]
    assert window.rows == []


def test_amount_sign_alone_is_not_trusted() -> None:
    # A negative `amount` with the credit side set is money in: debit/credit decide.
    window = parse_window(envelope([_BY_NAME["amount_sign_alone_disagrees_is_accepted"]["row"]]))
    assert [r.amount for r in window.rows] == [1234]
    assert window.rejected == []


def test_envelope_fields_and_full_row() -> None:
    row = {
        "id": "t1",
        "date": "2026-03-01",
        "description": "EXAMPLE",
        "amount": "-3.5",
        "debitAmount": "3.5",
        "creditAmount": "0",
        "currency": "GBP",
        "pending": False,
    }
    window = parse_window(envelope([row]))
    assert window.account_external_id == "acc_001"
    assert (window.since, window.until) == (date(2026, 2, 15), date(2026, 3, 1))
    assert window.rows == [
        NormalisedTransaction(
            "t1", date(2026, 3, 1), -350, "GBP", "EXAMPLE", "EXAMPLE", False, None
        )
    ]


def test_index_counts_across_pages() -> None:
    good = CASES[0]["row"]
    bad = {"id": ""}
    window = parse_window(envelope([good, bad], [good], [bad, good]))
    assert [r.index for r in window.rejected] == [1, 3]
    assert len(window.rows) == 3


def test_decimal_numbers_are_accepted() -> None:
    row = dict(CASES[0]["row"], amount=Decimal("-12.34"), debitAmount=Decimal("12.34"))
    assert [r.amount for r in parse_window(envelope([row])).rows] == [-1234]


def test_python_float_is_bad_row() -> None:
    row = dict(CASES[0]["row"], amount=-12.34)
    assert parse_window(envelope([row])).rejected == [Rejected(0, "bad_row")]


def test_bool_number_is_bad_row() -> None:
    row = dict(CASES[0]["row"], creditAmount=False)
    assert parse_window(envelope([row])).rejected == [Rejected(0, "bad_row")]


@pytest.mark.parametrize(
    "over",
    [
        {"from": None},
        {"to": "nope"},
        {"account_id": ""},
        {"pages": "x"},
        {"pages": [{"a": 1}]},
        {"pages": None},
    ],
)
def test_malformed_envelope_raises(over: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        parse_window(envelope(**over))


def test_missing_envelope_key_raises() -> None:
    env = envelope()
    del env["from"]
    with pytest.raises(ValueError):
        parse_window(env)


# --- parse_balance ---

FETCHED = datetime(2026, 7, 10, 23, 30, tzinfo=UTC)  # 00:30 on the 11th in London (BST)


def balance_env(**body: Any) -> dict[str, Any]:
    base: dict[str, Any] = {"amount": "1250.55", "currency": "GBP"}
    base.update(body)
    base = {k: v for k, v in base.items() if v is not ...}
    return {"source": "banksync", "bank_id": "b", "account_id": "acc_001", "body": base}


LONDON = ZoneInfo("Europe/London")
TOKYO = ZoneInfo("Asia/Tokyo")


def parse(env: dict[str, Any], default: str = "GBP", tz: ZoneInfo = LONDON) -> ParsedBalance | None:
    return parse_balance(env, fetched_at=FETCHED, default_currency=default, tz=tz)


def test_balance_parses_amount_and_currency() -> None:
    got = parse(balance_env(balanceAsOf="2026-07-09"))
    assert got == ParsedBalance("acc_001", date(2026, 7, 9), 125055, "GBP")


def test_balance_as_of_prefers_balance_as_of_then_retrieved_then_fetched() -> None:
    both = balance_env(balanceAsOf="2026-07-01", retrievedAt="2026-07-05T06:00:00Z")
    assert parse(both).as_of == date(2026, 7, 1)  # type: ignore[union-attr]
    retrieved = balance_env(balanceAsOf=None, retrievedAt="2026-07-05T06:00:00Z")
    assert parse(retrieved).as_of == date(2026, 7, 5)  # type: ignore[union-attr]
    assert parse(balance_env()).as_of == date(2026, 7, 11)  # type: ignore[union-attr]


def test_balance_date_vs_datetime_and_london_day() -> None:
    # A plain date is that date; a late UTC evening in summer is already the next London day.
    assert parse(balance_env(balanceAsOf="2026-07-09")).as_of == date(2026, 7, 9)  # type: ignore[union-attr]
    late = balance_env(balanceAsOf="2026-07-09T23:30:00Z")
    assert parse(late).as_of == date(2026, 7, 10)  # type: ignore[union-attr]
    winter = balance_env(balanceAsOf="2026-12-09T23:30:00Z")
    assert parse(winter).as_of == date(2026, 12, 9)  # type: ignore[union-attr]
    offset = balance_env(balanceAsOf="2026-07-09T23:30:00+00:00")
    assert parse(offset).as_of == date(2026, 7, 10)  # type: ignore[union-attr]
    naive = balance_env(balanceAsOf="2026-07-09T23:30:00")  # naive means UTC
    assert parse(naive).as_of == date(2026, 7, 10)  # type: ignore[union-attr]


def test_balance_day_follows_the_given_time_zone() -> None:
    # 15:30 UTC on 9 July is still the 9th in London but already the 10th in Tokyo.
    afternoon = balance_env(balanceAsOf="2026-07-09T15:30:00Z")
    assert parse(afternoon).as_of == date(2026, 7, 9)  # type: ignore[union-attr]
    assert parse(afternoon, tz=TOKYO).as_of == date(2026, 7, 10)  # type: ignore[union-attr]
    # With no date in the body, the fetch time is read in the same zone.
    fetched = datetime(2026, 7, 10, 15, 30, tzinfo=UTC)
    got = parse_balance(balance_env(), fetched_at=fetched, default_currency="GBP", tz=TOKYO)
    assert got is not None and got.as_of == date(2026, 7, 11)
    assert parse_balance(
        balance_env(), fetched_at=fetched, default_currency="GBP", tz=ZoneInfo("Pacific/Honolulu")
    ) == ParsedBalance("acc_001", date(2026, 7, 10), 125055, "GBP")


def test_balance_without_amount_is_none() -> None:
    assert parse(balance_env(amount=None)) is None
    assert parse(balance_env(amount=...)) is None


def test_balance_currency_falls_back_to_the_account() -> None:
    got = parse(balance_env(currency=None, amount="10.50"), default="eur")
    assert (got.currency, got.amount) == ("EUR", 1050)  # type: ignore[union-attr]
    assert parse(balance_env(currency="eur")).currency == "EUR"  # type: ignore[union-attr]


@pytest.mark.parametrize(
    "body",
    [
        {"amount": 1250.55},  # a float
        {"amount": True},
        {"amount": "abc"},
        {"amount": "NaN"},
        {"amount": "1.234"},  # too much precision for GBP
        {"amount": "1" + "0" * 30},
        {"currency": "pounds"},
        {"currency": "G1P"},
        {"currency": "ZZZ"},  # three letters, but not in ISO 4217
        {"balanceAsOf": "yesterday"},
        {"balanceAsOf": 20260709},
        {"balanceAsOf": None, "retrievedAt": "2026-13-45T00:00:00Z"},
    ],
)
def test_bad_balance_raises(body: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        parse(balance_env(**body))


def test_balance_envelope_without_body_or_account_raises() -> None:
    with pytest.raises(ValueError):
        parse({"account_id": "a", "body": []})
    with pytest.raises(ValueError):
        parse({"body": {"amount": "1"}})
