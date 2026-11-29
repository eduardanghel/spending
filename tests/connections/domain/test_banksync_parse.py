import json
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from connections.domain.banksync import NormalisedTransaction, Rejected, parse_window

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
