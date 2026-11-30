"""Pairing a credit that is itself a refund, and hand links racing a pairing (#288).

A transfer leg reverses no purchase. So pairing a credit drops its own auto refund link,
which frees the purchase's refund room, and a link Eddie made by hand on either leg makes
the pairing refuse. A hand link saved in the admin while a pairing is under way must never
end up on a transfer leg.
"""

from datetime import date
from typing import Any

import pytest
from django.core.exceptions import ValidationError
from django.db import connection
from django.test.utils import CaptureQueriesContext

from connections.models import Account
from ledger.models import Category, RefundLink, Transaction, TransferPair
from ledger.pipeline import StageContext
from ledger.services.refunds import link_window
from ledger.services.refunds import refunded_by as real_refunded_by
from ledger.services.review import ReviewStale, pair_with
from tests.factories import AccountFactory, RefundLinkFactory, TransactionFactory

MERCHANT = "Corner Grocer"


def _row(account: Account, amount: int, day: str, **kw: Any) -> Transaction:
    """A booked GBP row the FX stage has converted, so totals and the refunds stage see it."""
    fields: dict[str, Any] = {
        "booked_on": day,
        "merchant": MERCHANT,
        "flow_kind": "spend" if amount < 0 else "income",
        "converted": True,
    }
    fields.update(kw)
    return TransactionFactory.create(account=account, amount=amount, **fields)


def _fresh(row: Transaction) -> Transaction:
    return Transaction.objects.get(id=row.id)


def _refunded_purchase(method: str) -> tuple[Transaction, Transaction]:
    """A purchase on 10 November, and a credit for all of it linked as its refund.

    The credit is booked on the 12th, so a refunds run from the 21st never revisits it.
    """
    account = AccountFactory.create()
    groceries = Category.objects.get_or_create(name="Groceries")[0]
    purchase = _row(account, -2500, "2026-11-10", category=groceries, category_source="rule")
    credit = _row(
        account,
        2500,
        "2026-11-12",
        flow_kind="refund",
        category=groceries,
        category_source="refund",
    )
    RefundLinkFactory.create(refund_txn=credit, original_txn=purchase, method=method)
    return purchase, credit


def _debit_leg(amount: int = -2500) -> Transaction:
    """The other side of a transfer into the credit, from an account of its own."""
    return _row(AccountFactory.create(), amount, "2026-11-12", merchant="Transfer")


# --- the credit leg's own link ---------------------------------------------------------------


@pytest.mark.django_db
def test_pairing_a_credit_drops_its_auto_link_and_frees_the_purchase() -> None:
    purchase, credit = _refunded_purchase("auto")
    out = _debit_leg()

    pair_with(out.id, credit.id, require_pending=False)

    assert not RefundLink.objects.filter(refund_txn=credit).exists()
    got = _fresh(credit)
    assert got.flow_kind == "transfer"
    # The refunds stage gave the category, so it goes with the link.
    assert (got.category_id, got.category_source) == (None, "")
    assert _fresh(purchase).flow_kind == "spend"

    # A later refund, in a run whose window misses the credit, finds the room free again.
    later = _row(purchase.account, 2500, "2026-11-25")
    result = link_window(StageContext(since=date(2026, 11, 21), until=date(2026, 11, 30)))
    assert result.counts["linked"] == 1
    assert RefundLink.objects.get(refund_txn=later).original_txn_id == purchase.id


@pytest.mark.django_db
def test_pairing_from_the_credit_side_drops_its_link_too() -> None:
    _purchase, credit = _refunded_purchase("auto")
    out = _debit_leg()

    pair_with(credit.id, out.id, require_pending=False)

    assert not RefundLink.objects.filter(refund_txn=credit).exists()
    assert _fresh(credit).flow_kind == "transfer"


@pytest.mark.django_db
def test_a_credit_with_a_manual_category_keeps_it_when_unlinked() -> None:
    _purchase, credit = _refunded_purchase("auto")
    mine = Category.objects.create(name="Mine")
    Transaction.objects.filter(id=credit.id).update(category=mine, category_source="manual")

    pair_with(_debit_leg().id, credit.id, require_pending=False)

    got = _fresh(credit)
    assert (got.category_id, got.category_source) == (mine.id, "manual")


@pytest.mark.django_db
def test_pairing_a_credit_linked_by_hand_is_refused_naming_the_link() -> None:
    _purchase, credit = _refunded_purchase("manual")
    out = _debit_leg()
    link = RefundLink.objects.get(refund_txn=credit)

    with pytest.raises(ValidationError, match=rf"refund link {link.id}\b"):
        pair_with(out.id, credit.id, require_pending=False)

    assert not TransferPair.objects.exists()
    assert RefundLink.objects.filter(id=link.id, method="manual").exists()
    assert _fresh(credit).flow_kind == "refund"


@pytest.mark.django_db
def test_pairing_a_purchase_linked_by_hand_names_the_link() -> None:
    purchase, credit = _refunded_purchase("manual")
    into = _row(AccountFactory.create(), 2500, "2026-11-10")
    link = RefundLink.objects.get(refund_txn=credit)

    with pytest.raises(ValidationError, match=rf"refund link {link.id}\b"):
        pair_with(purchase.id, into.id, require_pending=False)

    assert not TransferPair.objects.exists()


@pytest.mark.django_db
def test_pairing_locks_the_credits_purchase_with_the_legs_debits_first() -> None:
    # The refunds stage locks purchases before credits, so the purchase is taken in the
    # same ordered statement as the legs, not after them (ledger.locking).
    purchase, credit = _refunded_purchase("auto")
    out = _debit_leg()
    assert purchase.id < credit.id < out.id

    with CaptureQueriesContext(connection) as ctx:
        pair_with(out.id, credit.id, require_pending=False)

    locks = [q["sql"] for q in ctx.captured_queries if "FOR UPDATE" in q["sql"]]
    debits_first = 'ORDER BY "ledger_transaction"."amount" >= 0 ASC, "ledger_transaction"."id" ASC'
    assert debits_first in locks[0], locks
    with connection.cursor() as cursor:
        cursor.execute(locks[0].replace(" FOR UPDATE", "").replace("%", "%%"))
        assert {r[0] for r in cursor.fetchall()} == {purchase.id, credit.id, out.id}


@pytest.mark.django_db
def test_a_link_made_after_the_read_makes_the_pairing_stale(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A credit linked between the unlocked read and the lock has an unlocked purchase.

    Locking it then would break the order, so the pairing gives up and changes nothing.
    """
    purchase, credit = _refunded_purchase("auto")
    out = _debit_leg()
    # The first read finds no link, as if the refunds stage linked the credit just after it.
    reads: list[object] = []

    def refunded_by(ids: Any) -> list[int]:
        reads.append(ids)
        return [] if len(reads) == 1 else real_refunded_by(ids)

    monkeypatch.setattr("ledger.services.review.refunded_by", refunded_by)

    with pytest.raises(ReviewStale):
        pair_with(out.id, credit.id, require_pending=False)

    assert not TransferPair.objects.exists()
    assert RefundLink.objects.filter(refund_txn=credit, original_txn=purchase).exists()
