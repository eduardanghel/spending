"""The staging ledger checks' helpers, proven on the CI database first."""

from datetime import UTC, date, datetime
from itertools import count
from typing import Any

import pytest

from connections.models import Account, Connection, RawRecord
from tests.acceptance.conftest import accounts_missing_booked_rows, accounts_without_windows
from tests.factories import (
    AccountFactory,
    ConnectionFactory,
    InstitutionFactory,
    RawRecordFactory,
    TransactionFactory,
)

pytestmark = pytest.mark.django_db

_seq = count()


def _account(connection: Connection, ext: str) -> Account:
    return AccountFactory.create(connection=connection, external_id=ext)


def _row(ext: str, *, pending: bool = False) -> dict[str, Any]:
    return {
        "id": ext,
        "date": "2026-11-05",
        "description": "SYNTH SHOP",
        "amount": "-1.00",
        "debitAmount": "1.00",
        "creditAmount": "0",
        "currency": "GBP",
        "pending": pending,
    }


def _window(connection: Connection, account_ext: str, *rows: dict[str, Any]) -> None:
    n = next(_seq)
    RawRecordFactory.create(
        connection=connection,
        kind=RawRecord.Kind.TRANSACTIONS,
        payload={
            "source": "banksync",
            "bank_id": "bank_1",
            "account_id": account_ext,
            "from": "2026-11-01",
            "to": "2026-11-14",
            "content_hash": f"c{n}",
            "pages": [list(rows)],
            "cache": [],
            "age": [],
        },
        fetched_at=datetime(2026, 11, 20, 8, n % 60, tzinfo=UTC),
        account_external_id=account_ext,
        content_hash=f"c{n}",
    )


def _transaction(account: Account, ext: str) -> None:
    TransactionFactory.create(
        account=account,
        external_id=ext,
        booked_on=date(2026, 11, 5),
        amount=-100,
        description="SYNTH SHOP",
    )


def test_only_accounts_whose_windows_hold_booked_rows_must_have_transactions() -> None:
    institution = InstitutionFactory.create(connector_type="banksync")
    conn = ConnectionFactory.create(institution=institution)
    lost = _account(conn, "acc_lost")  # booked rows stored, nothing in the ledger
    _window(conn, "acc_lost", _row("t1"))
    kept = _account(conn, "acc_kept")
    _window(conn, "acc_kept", _row("t2"))
    _transaction(kept, "t2")
    _account(conn, "acc_quiet")  # the provider sent empty windows: a brokerage, say
    _window(conn, "acc_quiet")
    _window(conn, "acc_quiet")
    _account(conn, "acc_pending")  # pending rows may be swept, so they prove nothing
    _window(conn, "acc_pending", _row("p1", pending=True))
    _account(conn, "acc_unread")  # no window stored at all

    accounts = Account.objects.filter(connection=conn).order_by("id")
    assert accounts_missing_booked_rows(accounts) == [lost.id]


def test_every_account_needs_a_stored_window_even_an_empty_one() -> None:
    institution = InstitutionFactory.create(connector_type="banksync")
    conn = ConnectionFactory.create(institution=institution)
    other = ConnectionFactory.create(institution=institution)
    _account(conn, "acc_read")
    _window(conn, "acc_read", _row("t1"))
    _account(conn, "acc_empty")  # read, and the provider sent nothing: that still counts
    _window(conn, "acc_empty")
    skipped = _account(conn, "acc_skipped")  # ingest never stored a window for it
    elsewhere = _account(conn, "acc_elsewhere")  # a window with its id, on another connection
    _window(other, "acc_elsewhere", _row("t2"))
    balances_only = _account(conn, "acc_balances")  # a non-transactions read doesn't cover it
    RawRecordFactory.create(
        connection=conn,
        kind=RawRecord.Kind.BALANCES,
        payload={"source": "banksync"},
        fetched_at=datetime(2026, 11, 20, 9, 0, tzinfo=UTC),
        account_external_id="acc_balances",
        content_hash="b1",
    )

    accounts = Account.objects.filter(connection=conn).order_by("id")
    assert accounts_without_windows(accounts) == [skipped.id, elsewhere.id, balances_only.id]
