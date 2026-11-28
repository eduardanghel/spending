from pathlib import Path

import pytest

from connections.connectors.base import ConnectorError
from connections.domain.banksync import ACCOUNT_TYPES, parse_accounts

FIXTURES = Path(__file__).parents[2] / "fixtures" / "banksync"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("Checking", "current"),
        ("current", "current"),
        ("savings", "savings"),
        ("credit card", "card"),
        ("CREDIT_CARD", "card"),
        ("credit-card", "card"),
        ("credit", "card"),
        ("Mortgage", "loan"),
        ("loan", "loan"),
        ("Brokerage", "broker"),
        ("investment", "broker"),
        ("crypto", None),
    ],
)
def test_account_type_mapping(raw: str, expected: str | None) -> None:
    body = {"data": [{"id": "a", "currency": "GBP", "accountName": "n", "accountType": raw}]}
    (info,) = parse_accounts(body)
    assert info.type == expected
    assert info.raw_type == raw


def test_account_types_table_keys_are_normalised() -> None:
    assert all(k == k.casefold() and not set(k) & set("-_ ") for k in ACCOUNT_TYPES)


def test_parse_accounts_fixture() -> None:
    import json

    body = json.loads((FIXTURES / "accounts.json").read_text())
    first, second = parse_accounts(body)
    assert (first.external_id, first.name, first.currency, first.type) == (
        "acc_001",
        "Everyday Current",
        "GBP",
        "current",
    )
    # A null accountName falls back to the id.
    assert (second.name, second.type) == ("acc_002", "card")


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"data": "nope"},
        {"data": [{"currency": "GBP"}]},
        {"data": [{"id": "a"}]},
        {"data": [{"id": "a", "currency": "POUNDS"}]},
        {"data": [{"id": "a", "currency": 5}]},
        {"data": ["x"]},
        {"data": [{"id": "a/b", "currency": "GBP"}]},
        {"data": [{"id": "..", "currency": "GBP"}]},
        {"data": [{"id": "a b", "currency": "GBP"}]},
        {"data": [{"id": "a" * 129, "currency": "GBP"}]},
    ],
)
def test_parse_accounts_bad_shape(body: dict[str, object]) -> None:
    with pytest.raises(ConnectorError) as exc:
        parse_accounts(body)
    assert exc.value.code == "bad_response"
