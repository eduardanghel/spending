from collections.abc import Callable
from typing import Any

import pytest

from connections.models import Account
from ledger.models import Transaction
from tests.factories import AccountFactory, TransactionFactory


@pytest.fixture
def account(db: None) -> Account:
    return AccountFactory.create(
        connection__institution__name="Synthetic Bank",
        external_id="acc-1",
        name="Synthetic current",
    )


@pytest.fixture
def make_txn(account: Account) -> Callable[..., Transaction]:
    def make(**overrides: Any) -> Transaction:
        return TransactionFactory.create(**{"account": account, **overrides})

    return make
