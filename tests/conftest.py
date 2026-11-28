import datetime as dt
from collections.abc import Callable
from typing import Any

import pytest

from connections.models import Account, Connection, Institution
from ledger.models import Transaction


@pytest.fixture
def account(db: None) -> Account:
    institution = Institution.objects.create(
        name="Synthetic Bank", country="GB", connector_type="manual"
    )
    connection = Connection.objects.create(institution=institution, status="active")
    return Account.objects.create(
        connection=connection,
        external_id="acc-1",
        name="Synthetic current",
        type="current",
        currency="GBP",
    )


@pytest.fixture
def make_txn(account: Account) -> Callable[..., Transaction]:
    counter = iter(range(1_000_000))

    def make(**overrides: Any) -> Transaction:
        n = next(counter)
        fields: dict[str, Any] = {
            "account": account,
            "dedupe_hash": f"hash-{n}",
            "booked_on": dt.date(2026, 11, 1),
            "amount": -1234,
            "currency": "GBP",
        }
        fields.update(overrides)
        return Transaction.objects.create(**fields)

    return make
