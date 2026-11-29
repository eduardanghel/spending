from typing import Any

import pytest

from connections.domain.banksync import flow_hint, parse_window
from connections.domain.hints import FlowHint


def _row(**extra: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "id": "t1",
        "date": "2026-03-01",
        "description": "EXAMPLE SHOP",
        "amount": "-12.34",
        "debitAmount": "12.34",
        "creditAmount": "0",
        "currency": "GBP",
        "pending": False,
    }
    row.update(extra)
    return row


@pytest.mark.parametrize(
    ("type_value", "want"),
    [
        ("transfer", "transfer"),
        (" Transfer ", "transfer"),
        ("FEE", "fee"),
        ("fee", "fee"),
        ("debit", ""),
        ("credit", ""),
        ("card", ""),
        ("", ""),
        (None, ""),
        (7, ""),
        (["transfer"], ""),
    ],
)
def test_only_the_documented_type_gives_a_hint(type_value: Any, want: str) -> None:
    assert flow_hint(_row(type=type_value)) == want


def test_missing_type_gives_no_hint() -> None:
    assert flow_hint(_row()) == ""


def test_category_fields_never_give_a_hint() -> None:
    row = _row(type="debit", category="Transfer", providerCategory="TRANSFER_OUT")
    assert flow_hint(row) == ""


def test_parse_sets_the_hint_on_the_row() -> None:
    window = parse_window(
        {
            "account_id": "acc_1",
            "from": "2026-03-01",
            "to": "2026-03-02",
            "pages": [[_row(type="transfer"), _row(id="t2", type="debit")]],
        }
    )
    assert [r.flow_hint for r in window.rows] == ["transfer", ""]


def test_hint_values_are_the_documented_set() -> None:
    assert {h.value for h in FlowHint} == {"interest", "fee", "repayment", "transfer", "refund"}
