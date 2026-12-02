"""`tests.rowlocks` must count every form of row lock, or lock-order tests stop checking it."""

import pytest

from tests.rowlocks import row_locks, rows_locked_by

SELECT = 'SELECT "ledger_transaction"."id" FROM "ledger_transaction" WHERE "id" IN (1, 2)'


@pytest.mark.parametrize(
    "clause",
    [
        " FOR UPDATE",
        " FOR NO KEY UPDATE",
        ' FOR UPDATE OF "ledger_transaction"',
        ' FOR NO KEY UPDATE OF "ledger_transaction"',
        " FOR UPDATE SKIP LOCKED",
        " FOR UPDATE NOWAIT",
        ' FOR NO KEY UPDATE OF "ledger_transaction" NOWAIT',
        ' FOR UPDATE OF "ledger_transaction" SKIP LOCKED',
    ],
)
def test_every_form_of_row_lock_counts(clause: str) -> None:
    assert row_locks([{"sql": SELECT + clause}]) == [SELECT + clause]


def test_a_plain_read_is_not_a_lock() -> None:
    assert row_locks([{"sql": SELECT}]) == []


@pytest.mark.django_db
def test_rows_locked_by_strips_a_trailing_lock_option() -> None:
    from tests.factories import TransactionFactory

    txn = TransactionFactory.create()
    sql = 'SELECT "ledger_transaction"."id" FROM "ledger_transaction"'
    assert rows_locked_by(sql + " FOR UPDATE SKIP LOCKED") == {txn.id}
    assert rows_locked_by(sql + ' FOR NO KEY UPDATE OF "ledger_transaction" NOWAIT') == {txn.id}
