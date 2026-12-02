"""The transfers stage keeps refund links off the legs it pairs (#297).

A leg with an auto link loses it when paired, as in `pair_with`, so the purchase can take
another refund. A leg Eddie linked by hand is his call: the stage leaves it unpaired and
doesn't flag it.
"""

import re
from datetime import date, timedelta
from typing import Any

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

from connections.models import Account
from ledger.models import Category, RefundLink, Transaction, TransferPair
from ledger.pipeline import StageContext
from ledger.services import legs as legs_module
from ledger.services.refunds import link_window
from ledger.services.transfers import match_window
from tests.factories import AccountFactory, RefundLinkFactory, TransactionFactory
from tests.rowlocks import DEBITS_FIRST_LOCK, row_locks, rows_locked_by, rows_updated_by

pytestmark = pytest.mark.django_db

DAY = date(2026, 11, 10)
# Long enough before DAY that the matcher never sees the purchase as a transfer leg.
LONG_AGO = DAY - timedelta(days=30)


def _txn(account: Account, amount: int, booked_on: date = DAY, **kw: Any) -> Transaction:
    fields: dict[str, Any] = {
        "booked_on": booked_on,
        "merchant": "Corner Grocer",
        "flow_kind": "spend" if amount < 0 else "income",
        "converted": True,
    }
    fields.update(kw)
    return TransactionFactory.create(account=account, amount=amount, **fields)


def _fresh(row: Transaction) -> Transaction:
    return Transaction.objects.get(id=row.id)


def _groceries() -> Category:
    return Category.objects.get_or_create(name="Groceries")[0]


def _credit_refunding(method: str) -> tuple[Transaction, Transaction, Transaction]:
    """A credit on DAY linked as the refund of an older purchase, and a debit matching it.

    The purchase is for more than the credit, so it can't pass for the debit's other leg.
    Returns (debit, credit, purchase).
    """
    home = AccountFactory.create()
    purchase = _txn(home, -7000, LONG_AGO, category=_groceries(), category_source="rule")
    credit = _txn(home, 5000, flow_kind="refund", category=_groceries(), category_source="refund")
    RefundLinkFactory.create(refund_txn=credit, original_txn=purchase, method=method)
    debit = _txn(AccountFactory.create(), -5000, merchant="Transfer")
    return debit, credit, purchase


def _purchase_refunded(method: str) -> tuple[Transaction, Transaction, Transaction]:
    """A debit on DAY with a later partial refund linked to it, and a credit matching it.

    Returns (debit, credit, refund).
    """
    home = AccountFactory.create()
    debit = _txn(home, -5000, category=_groceries(), category_source="rule")
    refund = _txn(
        home,
        1200,
        DAY + timedelta(days=20),
        flow_kind="refund",
        category=_groceries(),
        category_source="refund",
    )
    RefundLinkFactory.create(refund_txn=refund, original_txn=debit, method=method)
    credit = _txn(AccountFactory.create(), 5000, merchant="Transfer")
    return debit, credit, refund


def _run() -> Any:
    return match_window(StageContext(since=DAY, until=DAY))


def test_pairing_a_credit_with_an_auto_link_drops_the_link_and_frees_the_purchase() -> None:
    debit, credit, purchase = _credit_refunding("auto")

    result = _run()

    assert result.counts["pairs_created"] == 1
    assert TransferPair.objects.filter(out_txn=debit, in_txn=credit, method="auto").exists()
    assert not RefundLink.objects.exists()
    got = _fresh(credit)
    assert got.flow_kind == "transfer"
    assert (got.category_id, got.category_source) == (None, "")
    # A refund booked later, in a run that misses the credit, finds the room free.
    later = _txn(purchase.account, 7000, DAY + timedelta(days=5))
    link_window(StageContext(since=later.booked_on, until=later.booked_on))
    assert RefundLink.objects.get(refund_txn=later).original_txn_id == purchase.id


def test_pairing_a_purchase_drops_its_refunds_auto_links() -> None:
    debit, _credit, refund = _purchase_refunded("auto")

    result = _run()

    assert result.counts["pairs_created"] == 1
    assert not RefundLink.objects.exists()
    got = _fresh(refund)
    assert (got.category_id, got.category_source) == (None, "")
    assert got.flow_kind != "refund"
    assert _fresh(debit).flow_kind == "transfer"


@pytest.mark.parametrize("make", [_credit_refunding, _purchase_refunded])
def test_a_leg_linked_by_hand_is_never_paired_or_flagged(make: Any) -> None:
    debit, credit, _other = make("manual")
    link = RefundLink.objects.get()

    result = _run()

    assert result.counts["pairs_created"] == 0
    assert result.counts["ambiguous"] == 0
    assert not TransferPair.objects.exists()
    assert RefundLink.objects.filter(id=link.id, method="manual").exists()
    for row in (debit, credit):
        assert _fresh(row).review_reason != "transfer_ambiguous"


def test_an_auto_pair_whose_leg_is_linked_by_hand_is_removed() -> None:
    debit, credit, _purchase = _credit_refunding("manual")
    TransferPair.objects.create(out_txn=debit, in_txn=credit, method="auto", confidence=1)

    result = _run()

    assert result.counts["pairs_removed"] == 1
    assert not TransferPair.objects.exists()
    assert RefundLink.objects.filter(method="manual").exists()


def test_a_hand_link_made_after_the_read_stops_the_pair(monkeypatch: pytest.MonkeyPatch) -> None:
    """Eddie links a leg by hand between the stage's read and its lock: the link stands."""
    _credit_refunding("manual")
    real = legs_module.hand_links
    calls: list[object] = []

    def hand_links(ids: Any) -> list[RefundLink]:
        calls.append(ids)
        return [] if len(calls) == 1 else real(ids)

    monkeypatch.setattr("ledger.services.transfers.legs.hand_links", hand_links)

    result = _run()

    assert len(calls) == 2
    assert result.counts["pairs_created"] == 0
    assert not TransferPair.objects.exists()
    assert RefundLink.objects.filter(method="manual").exists()


def test_the_legs_and_their_links_rows_are_locked_together_debits_first() -> None:
    debit, credit, purchase = _credit_refunding("auto")

    with CaptureQueriesContext(connection) as ctx:
        _run()

    locks = [q["sql"] for q in ctx.captured_queries if "FOR UPDATE" in q["sql"]]
    debits_first = 'ORDER BY "ledger_transaction"."amount" >= 0 ASC, "ledger_transaction"."id" ASC'
    assert locks, "the stage locked nothing"
    assert debits_first in locks[0], locks
    with connection.cursor() as cursor:
        cursor.execute(locks[0].replace(" FOR UPDATE", "").replace("%", "%%"))
        assert {r[0] for r in cursor.fetchall()} == {debit.id, credit.id, purchase.id}


def _ambiguous_cluster() -> list[Transaction]:
    """One debit and two credits that match it equally well: all three are ambiguous."""
    return [
        _txn(AccountFactory.create(), -3300, merchant="Transfer"),
        _txn(AccountFactory.create(), 3300, merchant="Transfer"),
        _txn(AccountFactory.create(), 3300, merchant="Transfer"),
    ]


def test_the_rows_it_flags_are_locked_with_the_legs() -> None:
    # Every row the stage writes is locked in its one ordered statement (ledger.locking).
    debit, credit, purchase = _credit_refunding("auto")
    cluster = _ambiguous_cluster()

    with CaptureQueriesContext(connection) as ctx:
        result = _run()

    assert result.counts["ambiguous"] == 3
    locks = [q["sql"] for q in ctx.captured_queries if "FOR UPDATE" in q["sql"]]
    with connection.cursor() as cursor:
        cursor.execute(locks[0].replace(" FOR UPDATE", "").replace("%", "%%"))
        got = {r[0] for r in cursor.fetchall()}
    assert got == {debit.id, credit.id, purchase.id, *(r.id for r in cluster)}


def test_a_row_eddie_settles_after_the_read_is_not_flagged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Eddie marks a leg "not a transfer" between the stage's read and its lock: it stands."""
    cluster = _ambiguous_cluster()
    settled = cluster[1]
    real = legs_module.hold_legs

    def hold_legs(ids: Any, **kw: Any) -> Any:
        Transaction.objects.filter(id=settled.id).update(flow_kind_locked=True)
        return real(ids, **kw)

    monkeypatch.setattr("ledger.services.transfers.legs.hold_legs", hold_legs)

    result = _run()

    assert _fresh(settled).review_reason == ""
    assert _fresh(cluster[0]).review_reason == "transfer_ambiguous"
    # The count is of the rows the stage left flagged, not of what the first read saw.
    flagged = Transaction.objects.filter(review_reason="transfer_ambiguous").count()
    assert (flagged, result.counts["ambiguous"]) == (2, 2)


def test_a_row_paired_after_the_read_is_not_flagged(monkeypatch: pytest.MonkeyPatch) -> None:
    """Eddie pairs a leg between the stage's read and its lock: no ambiguous flag on it."""
    debit, credit, _spare = _ambiguous_cluster()
    real = legs_module.hold_legs

    def hold_legs(ids: Any, **kw: Any) -> Any:
        if not TransferPair.objects.exists():
            TransferPair.objects.create(out_txn=debit, in_txn=credit, method="manual", confidence=1)
        return real(ids, **kw)

    monkeypatch.setattr("ledger.services.transfers.legs.hold_legs", hold_legs)

    result = _run()

    for row in (debit, credit):
        assert _fresh(row).review_reason == ""
    assert result.counts["ambiguous"] == 1


def test_the_rows_it_flags_are_written_only_once_held() -> None:
    """The flag is written by a plain update, which never waits: it names only rows the
    stage's one ordered lock took (`ledger.locking`)."""
    cluster = _ambiguous_cluster()

    with CaptureQueriesContext(connection) as ctx:
        assert _run().counts["ambiguous"] == 3

    sqls = [q["sql"] for q in ctx.captured_queries]
    [lock] = row_locks(ctx.captured_queries)
    assert re.search(DEBITS_FIRST_LOCK, lock), lock
    held = rows_locked_by(lock)
    assert held == {r.id for r in cluster}
    updates = [(i, ids) for i, sql in enumerate(sqls) if (ids := rows_updated_by(sql))]
    assert updates, "the stage flagged nothing"
    for at, ids in updates:
        assert at > sqls.index(lock)
        assert ids <= held
