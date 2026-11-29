"""The refunds stage (spec S4.5): linking, re-runs, stale links, manual wins, netting."""

from datetime import date, timedelta
from itertools import count
from typing import Any

import pytest

from connections.models import Account, Connection, Institution
from ledger.domain.totals import TotalRow, totals
from ledger.models import Category, RefundLink, Rule, Transaction, TransferPair
from ledger.pipeline import StageContext
from ledger.services.categorise import categorise_window
from ledger.services.flow import classify_window
from ledger.services.refunds import link_window
from ledger.stages import RefundsStage
from ops.stages import SYNC_STAGES

pytestmark = pytest.mark.django_db

DAY = date(2026, 11, 10)
MERCHANT = "Synth Grocer"
_seq = count()


def _account(type: str = "card", connection: Connection | None = None) -> Account:
    n = next(_seq)
    if connection is None:
        inst = Institution.objects.create(
            name=f"Synthetic Bank {n}", country="GB", connector_type="banksync"
        )
        connection = Connection.objects.create(institution=inst, status="active")
    return Account.objects.create(
        connection=connection, external_id=f"acc_{n}", name="Synthetic", type=type, currency="GBP"
    )


def _txn(account: Account, amount: int, booked_on: date = DAY, **kw: Any) -> Transaction:
    fields: dict[str, Any] = {
        "account": account,
        "dedupe_hash": f"h-{next(_seq)}",
        "booked_on": booked_on,
        "amount": amount,
        "currency": "GBP",
        "amount_reporting": amount,
        "reporting_currency": "GBP",
        "fx_source": "none",
        "merchant": MERCHANT,
        "flow_kind": "spend" if amount < 0 else "income",
    }
    fields.update(kw)
    return Transaction.objects.create(**fields)


def _category(name: str = "Groceries") -> Category:
    return Category.objects.get_or_create(name=name)[0]


def _purchase(account: Account, amount: int = -5000, **kw: Any) -> Transaction:
    fields: dict[str, Any] = {"category": _category(), "category_source": "rule"}
    fields.update(kw)
    return _txn(account, amount, **fields)


def _card_credit(account: Account, amount: int = 2000, days_after: int = 5, **kw: Any) -> Any:
    fields: dict[str, Any] = {
        "flow_kind": "debt_repayment",
        "review_reason": "transfer_unmatched",
        "needs_review": True,
    }
    fields.update(kw)
    return _txn(account, amount, DAY + timedelta(days=days_after), **fields)


def _fresh(row: Transaction) -> Transaction:
    return Transaction.objects.get(id=row.id)


def _run(**kw: Any) -> Any:
    return link_window(StageContext(**kw))


def test_card_credit_becomes_refund_with_purchase_category() -> None:
    card = _account()
    purchase = _purchase(card)
    credit = _card_credit(card, category_suggestion=_category("Other"), category_review=True)
    result = _run()
    assert result.name == "refunds"
    assert result.ok
    assert result.counts == {"linked": 1, "kept": 0, "removed": 0, "cleared": 0}
    link = RefundLink.objects.get()
    assert (link.refund_txn_id, link.original_txn_id, link.method) == (
        credit.id,
        purchase.id,
        "auto",
    )
    got = _fresh(credit)
    assert got.flow_kind == "refund"
    assert got.category == purchase.category
    assert got.category_source == "refund"
    assert got.category_suggestion is None
    assert got.category_review is False
    assert got.review_reason == ""
    assert got.needs_review is False
    untouched = _fresh(purchase)
    assert untouched.updated_at == purchase.updated_at


def test_rerun_keeps_one_link() -> None:
    card = _account()
    _purchase(card)
    credit = _card_credit(card)
    _run()
    before = _fresh(credit)
    again = _run()
    assert again.counts == {"linked": 0, "kept": 1, "removed": 0, "cleared": 0}
    assert RefundLink.objects.count() == 1
    assert _fresh(credit).updated_at == before.updated_at


def test_flow_stage_keeps_refund_kind_for_linked_row() -> None:
    card = _account()
    _purchase(card)
    credit = _card_credit(card)
    _run()
    classify_window(StageContext())
    got = _fresh(credit)
    assert (got.flow_kind, got.review_reason, got.needs_review) == ("refund", "", False)
    categorise_window(StageContext())
    assert _fresh(credit).category_source == "refund"
    assert _run().counts["kept"] == 1


def test_whole_sync_order_is_stable() -> None:
    """Flow kind, categorise and refunds, run twice in the sync's order, settle at once."""
    card = _account()
    category = _category()
    Rule.objects.create(match_merchant_exact=MERCHANT, set_category=category, priority=1)
    purchase = _txn(card, -5000, flow_kind="")
    credit = _txn(card, 2000, DAY + timedelta(days=3), flow_kind="")
    ctx = StageContext()
    for _ in range(2):
        classify_window(ctx)
        categorise_window(ctx)
        _run()
    stamps = {r.id: r.updated_at for r in Transaction.objects.all()}
    classify_window(ctx)
    categorise_window(ctx)
    assert _run().counts == {"linked": 0, "kept": 1, "removed": 0, "cleared": 0}
    assert {r.id: r.updated_at for r in Transaction.objects.all()} == stamps
    got = _fresh(credit)
    assert (got.flow_kind, got.category, got.category_source) == ("refund", category, "refund")
    assert _fresh(purchase).category_source == "rule"


def test_stale_auto_link_removed_and_category_cleared() -> None:
    card = _account()
    _purchase(card)
    credit = _card_credit(card)
    _run()
    Transaction.objects.filter(id=credit.id).update(amount=6000, amount_reporting=6000)
    result = _run()
    assert result.counts == {"linked": 0, "kept": 0, "removed": 1, "cleared": 0}
    assert not RefundLink.objects.exists()
    got = _fresh(credit)
    assert (got.category, got.category_source) == (None, "")


def test_link_removed_when_the_purchase_stops_qualifying() -> None:
    card = _account()
    purchase = _purchase(card)
    credit = _card_credit(card)
    _run()
    Transaction.objects.filter(id=purchase.id).update(flow_kind="transfer")
    assert _run().counts["removed"] == 1
    assert _fresh(credit).category_source == ""


def test_deleted_purchase_clears_the_refund_category() -> None:
    card = _account()
    purchase = _purchase(card)
    credit = _card_credit(card)
    _run()
    purchase.delete()  # the link goes with it
    assert _run().counts == {"linked": 0, "kept": 0, "removed": 0, "cleared": 1}
    got = _fresh(credit)
    assert (got.category, got.category_source) == (None, "")


def test_link_moves_when_a_better_purchase_appears() -> None:
    card = _account()
    older = _purchase(card, booked_on=DAY - timedelta(days=10))
    credit = _card_credit(card)
    _run()
    newer = _purchase(card, category=_category("Eating out"))
    assert _run().counts["linked"] == 1
    link = RefundLink.objects.get()
    assert link.original_txn_id == newer.id != older.id
    assert _fresh(credit).category == newer.category


def test_kept_link_follows_the_purchase_category() -> None:
    card = _account()
    purchase = _purchase(card)
    credit = _card_credit(card)
    _run()
    mine = _category("Gifts")
    Transaction.objects.filter(id=purchase.id).update(category=mine, category_source="manual")
    assert _run().counts["kept"] == 1
    assert (_fresh(credit).category, _fresh(credit).category_source) == (mine, "refund")


def test_uncategorised_purchase_leaves_refund_to_the_categoriser() -> None:
    card = _account()
    _purchase(card, category=None, category_source="")
    credit = _card_credit(card)
    assert _run().counts["linked"] == 1
    got = _fresh(credit)
    assert (got.flow_kind, got.category, got.category_source) == ("refund", None, "")


def test_manual_link_never_touched() -> None:
    card = _account()
    purchase = _purchase(card)
    credit = _card_credit(card, merchant="Something Else", flow_kind="refund")
    other = _category("Other")
    Transaction.objects.filter(id=credit.id).update(category=other, category_source="model")
    link = RefundLink.objects.create(refund_txn=credit, original_txn=purchase)
    assert link.method == "manual"
    before = _fresh(credit)
    assert _run().counts == {"linked": 0, "kept": 0, "removed": 0, "cleared": 0}
    assert RefundLink.objects.get().original_txn_id == purchase.id
    after = _fresh(credit)
    assert (after.category, after.category_source) == (other, "model")
    assert after.updated_at == before.updated_at


def test_manual_link_uses_up_room() -> None:
    card = _account()
    purchase = _purchase(card)
    manual = _card_credit(card, 4000, flow_kind="refund", review_reason="", needs_review=False)
    RefundLink.objects.create(refund_txn=manual, original_txn=purchase, method="manual")
    late = _card_credit(card, 2000, days_after=6)
    assert _run().counts["linked"] == 0
    assert not RefundLink.objects.filter(refund_txn=late).exists()


def test_manual_category_kept_on_a_linked_refund() -> None:
    card = _account()
    _purchase(card)
    mine = _category("Gifts")
    credit = _card_credit(card, category=mine, category_source="manual")
    assert _run().counts["linked"] == 1
    got = _fresh(credit)
    assert (got.flow_kind, got.category, got.category_source) == ("refund", mine, "manual")


def test_income_and_refund_kinds_are_candidates() -> None:
    current = _account("current")
    _purchase(current, -9000)
    income = _txn(current, 1000, DAY + timedelta(days=1), flow_kind="income")
    refund = _txn(current, 1000, DAY + timedelta(days=2), flow_kind="refund")
    assert _run().counts["linked"] == 2
    assert set(RefundLink.objects.values_list("refund_txn_id", flat=True)) == {income.id, refund.id}


def test_rows_that_are_not_candidates() -> None:
    card = _account()
    _purchase(card, -90000)
    plain_repayment = _txn(card, 100, DAY + timedelta(days=1), flow_kind="debt_repayment")
    unconverted = _card_credit(
        card, 100, amount_reporting=None, reporting_currency="", fx_source=""
    )
    locked = _card_credit(card, 100, flow_kind_locked=True)
    pending = _card_credit(card, 100, status="pending")
    blank = _card_credit(card, 100, merchant="")
    paired = _card_credit(card, 100)
    TransferPair.objects.create(
        out_txn=_txn(_account("current"), -100, merchant=""),
        in_txn=paired,
        confidence="0.9",
        method="auto",
    )
    assert _run().counts["linked"] == 0
    for row in (plain_repayment, unconverted, locked, pending, blank, paired):
        assert _fresh(row).category_source == ""


def test_purchase_before_the_window_is_found() -> None:
    card = _account()
    _purchase(card, booked_on=DAY - timedelta(days=115))
    _card_credit(card)
    assert _run(since=DAY + timedelta(days=5)).counts["linked"] == 1


def test_windowed_run_counts_links_outside_the_window_as_used_room() -> None:
    card = _account()
    purchase = _purchase(card)
    _card_credit(card, 3000, days_after=1)
    _run()
    late = _card_credit(card, 3000, days_after=20)
    assert _run(since=DAY + timedelta(days=10)).counts == {
        "linked": 0,
        "kept": 0,
        "removed": 0,
        "cleared": 0,
    }
    assert RefundLink.objects.filter(original_txn=purchase).count() == 1
    assert not RefundLink.objects.filter(refund_txn=late).exists()


def test_connection_scoping() -> None:
    card, elsewhere = _account(), _account()
    _purchase(card)
    _purchase(elsewhere)
    _card_credit(card)
    theirs = _card_credit(elsewhere)
    assert _run(connection_ids=(card.connection_id,)).counts["linked"] == 1
    assert not RefundLink.objects.filter(refund_txn=theirs).exists()


def test_another_account_on_the_same_connection_never_links() -> None:
    card = _account()
    sibling = _account(connection=card.connection)
    _purchase(sibling)
    _card_credit(card)
    assert _run().counts["linked"] == 0


def test_category_netting() -> None:
    card = _account()
    groceries = _category()
    _purchase(card, -5000, category=groceries)
    _card_credit(card, 2000)
    _run()
    rows = Transaction.objects.filter(category=groceries)
    got = totals(
        [
            TotalRow(
                r.amount_reporting,
                r.reporting_currency,
                r.amount,
                r.flow_kind,
                r.status,
                r.needs_review,
            )
            for r in rows
        ],
        currency="GBP",
    )
    assert rows.count() == 2
    assert got.spend == 3000


def test_stage_wrapper_and_sync_order() -> None:
    assert RefundsStage().name == "refunds"
    assert RefundsStage().run(StageContext()).name == "refunds"
    names = [s.name for s in SYNC_STAGES]
    assert names.index("refunds") == names.index("categorise") + 1
