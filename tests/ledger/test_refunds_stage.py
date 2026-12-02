"""The refunds stage (spec S4.5): linking, re-runs, stale links, manual wins, netting."""

import contextlib
import logging
import re
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

import pytest
from django.db import connection, transaction
from django.test.utils import CaptureQueriesContext

from connections.models import Account, Connection
from ledger.domain.accounts import as_account_type
from ledger.domain.totals import TotalRow, totals
from ledger.models import Category, RefundLink, Transaction
from ledger.pipeline import StageContext
from ledger.services.categorise import categorise_window
from ledger.services.flow import classify_window
from ledger.services.refunds import link_window
from ledger.stages import RefundsStage
from ops.stages import SYNC_STAGES
from tests.factories import (
    AccountFactory,
    ConnectionFactory,
    RefundLinkFactory,
    RuleFactory,
    TransactionFactory,
    TransferPairFactory,
)
from tests.rowlocks import (
    DEBITS_FIRST_LOCK,
    after_row_lock,
    backend_pid,
    rows_locked_by,
    wait_until_blocked,
)

pytestmark = pytest.mark.django_db

DAY = date(2026, 11, 10)
MERCHANT = "Synth Grocer"


def _account(type: str = "card", connection: Connection | None = None) -> Account:
    if connection is None:
        connection = ConnectionFactory.create()
    return AccountFactory.create(connection=connection, type=type)


def _txn(account: Account, amount: int, booked_on: date = DAY, **kw: Any) -> Transaction:
    fields: dict[str, Any] = {
        "booked_on": booked_on,
        "amount_reporting": amount,
        "reporting_currency": "GBP",
        "fx_source": "none",
        "merchant": MERCHANT,
        "flow_kind": "spend" if amount < 0 else "income",
    }
    fields.update(kw)
    return TransactionFactory.create(account=account, amount=amount, **fields)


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
    RuleFactory.create(match_merchant_exact=MERCHANT, set_category=category, priority=1)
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
    """The stage never moves or deletes a manual link, nor changes its row's kind."""
    card = _account()
    purchase = _purchase(card)
    credit = _card_credit(card, merchant="Something Else", flow_kind="refund")
    link = RefundLinkFactory.create(refund_txn=credit, original_txn=purchase)
    assert link.method == "manual"
    _purchase(card, merchant="Something Else")  # a better auto match the stage must ignore
    assert _run().counts == {"linked": 0, "kept": 0, "removed": 0, "cleared": 0}
    kept = RefundLink.objects.get()
    assert (kept.id, kept.original_txn_id, kept.method) == (link.id, purchase.id, "manual")
    after = _fresh(credit)
    assert (after.flow_kind, after.review_reason, after.needs_review) == (
        "refund",
        "transfer_unmatched",
        True,
    )


def test_manual_link_uses_up_room() -> None:
    card = _account()
    purchase = _purchase(card)
    manual = _card_credit(card, 4000, flow_kind="refund", review_reason="", needs_review=False)
    RefundLinkFactory.create(refund_txn=manual, original_txn=purchase, method="manual")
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
    TransferPairFactory.create(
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
                account_type=as_account_type(r.account.type),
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


# --- currencies, locks and manual links (#215) ----------------------------------------------


_EUR_RATE: dict[str, Any] = {"fx_rate": Decimal("0.8667"), "fx_source": "ecb"}


def _refund_row(account: Account, amount: int, days_after: int = 5, **kw: Any) -> Transaction:
    fields: dict[str, Any] = {"flow_kind": "refund"}
    fields.update(kw)
    return _txn(account, amount, DAY + timedelta(days=days_after), **fields)


def test_cross_currency_manual_link_leaves_the_room_alone() -> None:
    """A EUR refund hand-linked to a GBP purchase isn't counted in pence against it."""
    card = _account()
    purchase = _purchase(card, -5000)
    euros = _refund_row(
        card, 4500, days_after=1, currency="EUR", amount_reporting=3900, **_EUR_RATE
    )
    RefundLinkFactory.create(refund_txn=euros, original_txn=purchase, method="manual")
    first = _card_credit(card, 3000, days_after=2)
    second = _card_credit(card, 2000, days_after=3)
    too_many = _card_credit(card, 1, days_after=4)
    assert _run().counts["linked"] == 2
    linked = set(RefundLink.objects.filter(method="auto").values_list("refund_txn_id", flat=True))
    assert linked == {first.id, second.id}
    assert not RefundLink.objects.filter(refund_txn=too_many).exists()
    assert RefundLink.objects.get(refund_txn=euros).method == "manual"


def test_same_currency_manual_link_still_uses_room_next_to_partial_refunds() -> None:
    card = _account()
    purchase = _purchase(card, -5000)
    manual = _refund_row(card, 2000, days_after=1)
    RefundLinkFactory.create(refund_txn=manual, original_txn=purchase, method="manual")
    fits = _card_credit(card, 3000, days_after=2)
    over = _card_credit(card, 1, days_after=3)
    assert _run().counts["linked"] == 1
    assert RefundLink.objects.get(refund_txn=fits).original_txn_id == purchase.id
    assert not RefundLink.objects.filter(refund_txn=over).exists()


def test_purchase_in_another_currency_is_never_linked() -> None:
    card = _account()
    _purchase(card, -5000, currency="EUR", amount_reporting=-4300, **_EUR_RATE)
    credit = _card_credit(card, 2000)
    assert _run().counts["linked"] == 0
    assert not RefundLink.objects.filter(refund_txn=credit).exists()


def test_lock_as_refund_keeps_the_link_and_category() -> None:
    card = _account()
    purchase = _purchase(card)
    credit = _card_credit(card)
    _run()
    Transaction.objects.filter(id=credit.id).update(flow_kind="refund", flow_kind_locked=True)
    before = _fresh(credit)
    assert _run().counts == {"linked": 0, "kept": 1, "removed": 0, "cleared": 0}
    assert RefundLink.objects.get(refund_txn=credit).original_txn_id == purchase.id
    got = _fresh(credit)
    assert (got.flow_kind, got.flow_kind_locked) == ("refund", True)
    assert (got.category, got.category_source) == (purchase.category, "refund")
    assert got.updated_at == before.updated_at


def test_lock_as_refund_survives_the_flow_and_categorise_stages() -> None:
    card = _account()
    purchase = _purchase(card, category_source="manual")  # no rule to lose
    credit = _card_credit(card)
    _run()
    Transaction.objects.filter(id=credit.id).update(flow_kind="refund", flow_kind_locked=True)
    ctx = StageContext()
    classify_window(ctx)
    categorise_window(ctx)
    _run()
    got = _fresh(credit)
    assert RefundLink.objects.filter(refund_txn=credit, original_txn=purchase).exists()
    assert (got.flow_kind, got.category_source) == ("refund", "refund")


def test_row_locked_as_refund_is_linked() -> None:
    """Eddie saying it's a refund is reason enough to look for its purchase."""
    card = _account()
    purchase = _purchase(card)
    credit = _refund_row(card, 2000, flow_kind_locked=True)
    assert _run().counts["linked"] == 1
    assert RefundLink.objects.get(refund_txn=credit).original_txn_id == purchase.id
    got = _fresh(credit)
    assert (got.flow_kind, got.flow_kind_locked) == ("refund", True)
    assert (got.category, got.category_source) == (purchase.category, "refund")


def test_lock_as_income_drops_the_link_and_category() -> None:
    card = _account()
    _purchase(card)
    credit = _card_credit(card)
    _run()
    Transaction.objects.filter(id=credit.id).update(flow_kind="income", flow_kind_locked=True)
    assert _run().counts == {"linked": 0, "kept": 0, "removed": 1, "cleared": 0}
    assert not RefundLink.objects.exists()
    got = _fresh(credit)
    assert (got.flow_kind, got.category, got.category_source) == ("income", None, "")


def test_manual_link_copies_the_purchase_category() -> None:
    card = _account()
    purchase = _purchase(card, category_source="manual")  # no rule to lose
    credit = _refund_row(card, 2000, merchant="Something Else")
    Transaction.objects.filter(id=credit.id).update(
        category=_category("Other"), category_source="model", category_review=True
    )
    RefundLinkFactory.create(refund_txn=credit, original_txn=purchase, method="manual")
    assert _run().counts == {"linked": 0, "kept": 0, "removed": 0, "cleared": 0}
    got = _fresh(credit)
    assert (got.category, got.category_source, got.category_review) == (
        purchase.category,
        "refund",
        False,
    )
    assert RefundLink.objects.get().method == "manual"

    # A re-run changes nothing, and the categoriser leaves the copy alone.
    stamp = got.updated_at
    categorise_window(StageContext())
    assert _run().counts == {"linked": 0, "kept": 0, "removed": 0, "cleared": 0}
    assert _fresh(credit).updated_at == stamp
    assert _fresh(credit).category_source == "refund"


def test_manual_link_keeps_a_manual_category() -> None:
    card = _account()
    purchase = _purchase(card)
    mine = _category("Gifts")
    credit = _refund_row(card, 2000, category=mine, category_source="manual")
    RefundLinkFactory.create(refund_txn=credit, original_txn=purchase, method="manual")
    before = _fresh(credit)
    _run()
    got = _fresh(credit)
    assert (got.category, got.category_source) == (mine, "manual")
    assert got.updated_at == before.updated_at


def test_manual_link_follows_the_purchase_even_outside_the_window() -> None:
    card = _account()
    purchase = _purchase(card, booked_on=DAY - timedelta(days=300))
    credit = _refund_row(card, 2000, days_after=30)
    RefundLinkFactory.create(refund_txn=credit, original_txn=purchase, method="manual")
    _run(since=DAY + timedelta(days=20))
    got = _fresh(credit)
    assert (got.category, got.category_source) == (purchase.category, "refund")


def test_manual_link_to_an_uncategorised_purchase_drops_a_stale_copy() -> None:
    card = _account()
    purchase = _purchase(card)
    credit = _refund_row(card, 2000)
    RefundLinkFactory.create(refund_txn=credit, original_txn=purchase, method="manual")
    _run()
    Transaction.objects.filter(id=purchase.id).update(category=None, category_source="")
    _run()
    got = _fresh(credit)
    assert (got.category, got.category_source) == (None, "")


def test_deleting_a_manual_link_clears_the_copied_category() -> None:
    card = _account()
    purchase = _purchase(card)
    credit = _refund_row(card, 2000, merchant="Something Else")
    link = RefundLinkFactory.create(refund_txn=credit, original_txn=purchase, method="manual")
    _run()
    link.delete()
    assert _run().counts["cleared"] == 1
    got = _fresh(credit)
    assert (got.category, got.category_source) == (None, "")


def test_manual_link_nets_its_purchase_category() -> None:
    card = _account()
    groceries = _category()
    purchase = _purchase(card, -5000, category=groceries)
    credit = _refund_row(card, 1500, merchant="Synth Grocer Returns")
    RefundLinkFactory.create(refund_txn=credit, original_txn=purchase, method="manual")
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
                account_type=as_account_type(r.account.type),
            )
            for r in rows
        ],
        currency="GBP",
    )
    assert got.spend == 3500


# --- lock order (#245) ----------------------------------------------------------------------


def _locks(queries: list[dict[str, str]]) -> list[str]:
    return [q["sql"] for q in queries if "FOR UPDATE" in q["sql"]]


class _Undo(Exception):
    pass


def _table(sql: str) -> str:
    """The table a query reads from, ignoring any subqueries after it."""
    found = re.match(r'SELECT .*? FROM "(\w+)"', sql)
    assert found, sql
    return found.group(1)


def test_the_stage_locks_every_row_in_one_statement_debits_first() -> None:
    """Rows locked over several statements can deadlock against an edit locking the same
    rows in one, because a later statement may take a debit after credits.

    The scene reaches every row the stage writes or copies from: a new link, a link gone
    stale because its row was locked as income, a manual link and an orphaned copy.
    """
    card = _account()
    linked = _purchase(card)
    kept = _card_credit(card)
    bought = _purchase(card, -3000, merchant="Synth Chemist")
    gone = _card_credit(card, 1000, merchant="Synth Chemist")
    _run()
    Transaction.objects.filter(id=gone.id).update(flow_kind="income", flow_kind_locked=True)
    hand = _refund_row(card, 500, merchant="Something Else")
    RefundLink.objects.create(refund_txn=hand, original_txn=linked, method="manual")
    orphan = _refund_row(
        card, 700, merchant="Orphan", category=_category(), category_source="refund"
    )

    counts: dict[str, int] = {}
    # Rolled back, so the lock query can be run again on the rows it saw.
    with CaptureQueriesContext(connection) as ctx, contextlib.suppress(_Undo), transaction.atomic():
        counts = _run().counts
        raise _Undo
    assert counts == {"linked": 0, "kept": 1, "removed": 1, "cleared": 1}

    locks = _locks(ctx.captured_queries)
    rows = [sql for sql in locks if _table(sql) == "ledger_transaction"]
    assert len(rows) == 1, locks
    assert re.search(DEBITS_FIRST_LOCK, rows[0]), rows[0]
    everything = {linked.id, kept.id, bought.id, gone.id, hand.id, orphan.id}
    assert rows_locked_by(rows[0]) == everything
    [links] = [sql for sql in locks if sql not in rows]
    assert re.search(r'ORDER BY "ledger_refundlink"\."id" ASC FOR UPDATE', links), links


def test_linking_clears_the_transfer_item_on_a_row_locked_as_refund() -> None:
    """Eddie locked the row as a refund, so it is not an unmatched transfer either.

    The flag can only be left over from before the lock (set_kind clears it), and once the
    row is linked nothing about it is in doubt, so the stage clears the item.
    """
    card = _account()
    purchase = _purchase(card)
    credit = _refund_row(
        card,
        2000,
        flow_kind_locked=True,
        review_reason="transfer_unmatched",
        needs_review=True,
    )
    assert _run().counts["linked"] == 1
    assert RefundLink.objects.get(refund_txn=credit).original_txn_id == purchase.id
    got = _fresh(credit)
    assert (got.flow_kind, got.flow_kind_locked) == ("refund", True)
    assert (got.review_reason, got.needs_review) == ("", False)


@pytest.mark.django_db(transaction=True)
def test_admin_edit_and_refunds_run_on_one_purchase_both_finish(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The edit holds the purchase, about to lock its refund, when the run starts. The run
    locks the purchase before the refund, so it waits with nothing held. Were the refund
    locked first, the run would hold it and wait for the purchase, which the edit holds
    while it waits for the refund."""
    import threading

    from ledger.services import review
    from ledger.services.refunds import follow_purchases as real_follow

    a = _account()
    purchase = _purchase(a)
    refund = _card_credit(
        a,
        flow_kind="refund",
        review_reason="",
        needs_review=False,
        category=_category(),
        category_source="refund",
    )
    RefundLink.objects.create(refund_txn=refund, original_txn=purchase, method="auto")
    household = _category("Household")
    stage_pid = backend_pid()
    holding = threading.Event()
    failures: list[BaseException] = []

    def follow_once_the_run_waits(*args: Any, **kwargs: Any) -> Any:
        # In the edit, holding the purchase: let the run start, and go on once it is stuck.
        holding.set()
        wait_until_blocked(stage_pid)
        return real_follow(*args, **kwargs)

    monkeypatch.setattr(review, "follow_purchases", follow_once_the_run_waits)

    def edit() -> None:
        try:
            # What TransactionAdmin.save_model does for a new category on the purchase.
            review.edit_transaction(purchase.id, {"category_id": household.id})
        except BaseException as exc:  # reported by the main thread
            failures.append(exc)
        finally:
            holding.set()
            connection.close()

    editor = threading.Thread(target=edit)
    editor.start()
    assert holding.wait(10), failures
    link_window(StageContext())
    editor.join(10)
    assert not editor.is_alive()
    assert not failures
    assert _fresh(purchase).category_id == household.id
    # The run read the edited purchase, so the refund nets in its new category.
    assert _fresh(refund).category_id == household.id
    assert RefundLink.objects.get().original_txn_id == purchase.id


@pytest.mark.django_db(transaction=True)
def test_apply_to_similar_and_refunds_run_on_the_same_rows_both_finish(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Eddie categorises a credit and applies it to a purchase with the same merchant.

    The edit holds both rows when the run starts. The run locks the purchase before the
    credit, so it waits with nothing held. Were the edit to lock the credit and only then
    the similar purchase, it would wait for the run, which waits for the credit.
    """
    import threading

    from ledger.services import review

    a = _account()
    similar = _purchase(a)
    credit = _txn(a, 2000, DAY + timedelta(days=5), flow_kind="income")
    household = _category("Household")
    stage_pid = backend_pid()
    holding = threading.Event()
    failures: list[BaseException] = []
    changed: list[int] = []
    real_learn = review._learn

    def learn_while_the_run_waits(*args: Any, **kwargs: Any) -> Any:
        # In the edit, after its row locks: let the run start, and go on once it is stuck.
        holding.set()
        wait_until_blocked(stage_pid)
        return real_learn(*args, **kwargs)

    monkeypatch.setattr(review, "_learn", learn_while_the_run_waits)

    def edit() -> None:
        try:
            changed.append(
                review.set_category(
                    credit.id, household.id, apply_to_similar=True, require_pending=False
                )
            )
        except BaseException as exc:  # reported by the main thread
            failures.append(exc)
        finally:
            holding.set()
            connection.close()

    editor = threading.Thread(target=edit)
    editor.start()
    assert holding.wait(10), failures
    link_window(StageContext())
    editor.join(10)
    assert not editor.is_alive()
    assert not failures
    assert changed == [2]
    got = _fresh(credit)
    assert (got.category_id, got.category_source) == (household.id, "manual")
    assert _fresh(similar).category_id == household.id


def test_a_purchase_not_locked_up_front_is_left_for_the_next_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A credit that appears between the run's first read and its lock may refund a
    purchase the run didn't lock. Locking it then would take a debit after credits, so the
    refund waits for the next run. The purchase may also have been deleted by then."""
    import ledger.services.refunds as stage

    a = _account()
    _card_credit(a)  # a candidate, so the run looks for purchases near it
    other = _account()
    real_near = stage._purchases_near
    late: list[Transaction] = []

    def near_then_insert(*args: Any, **kwargs: Any) -> Any:
        if not late:
            # Committed by another writer after the run's first read of the candidates.
            purchase = _purchase(other, merchant="Synth Chemist")
            refund = _card_credit(other, merchant="Synth Chemist")
            late.extend([purchase, refund])
        return real_near(*args, **kwargs)

    monkeypatch.setattr(stage, "_purchases_near", near_then_insert)
    result = _run()
    purchase, refund = late
    assert result.ok
    assert not RefundLink.objects.filter(refund_txn=refund).exists()
    assert _fresh(refund).flow_kind == "debt_repayment"

    monkeypatch.setattr(stage, "_purchases_near", real_near)
    assert _run().counts["linked"] == 1
    assert RefundLink.objects.get(refund_txn=refund).original_txn_id == purchase.id


def test_a_newer_purchase_not_locked_up_front_leaves_the_existing_link_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A refund that became a candidate after the run's first read is linked only among the
    purchases the run locked. A newer purchase it didn't lock would win the match, but then
    the link it has would be dropped as stale for a purchase it can't use."""
    import ledger.services.refunds as stage

    a = _account()
    purchase = _purchase(a)
    refund = _card_credit(
        a, flow_kind="income", flow_kind_locked=True, category=_category("Salary")
    )
    RefundLink.objects.create(refund_txn=refund, original_txn=purchase, method="auto")
    _card_credit(_account())  # a candidate elsewhere, so the run looks for purchases
    real_near = stage._purchases_near
    newer: list[Transaction] = []

    def near_then_change(*args: Any, **kwargs: Any) -> Any:
        if not newer:
            # Committed by other writers after the run's first read of the candidates.
            Transaction.objects.filter(id=refund.id).update(flow_kind_locked=False)
            newer.append(_purchase(a, booked_on=DAY + timedelta(days=1)))
        return real_near(*args, **kwargs)

    monkeypatch.setattr(stage, "_purchases_near", near_then_change)
    counts = _run().counts
    assert (counts["kept"], counts["removed"]) == (1, 0)
    assert RefundLink.objects.get(refund_txn=refund).original_txn_id == purchase.id
    assert _fresh(refund).category_id == purchase.category_id


# --- rows the lock missed (#348) ------------------------------------------------------------


def test_a_stale_auto_link_on_a_row_the_lock_missed_loses_its_copy_next_run() -> None:
    """An auto link committed after the lock, on a row the lock didn't take, is still
    decided again: it is stale, so it goes. The row's copied category can't be cleared
    without a lock taken late, so it waits, and the next run clears it as an orphan."""
    card = _account()
    purchase = _purchase(card)
    # Locked by Eddie as income: no candidate, so the lock doesn't take it.
    credit = _card_credit(card, flow_kind="income", flow_kind_locked=True)

    def link() -> None:
        RefundLink.objects.create(refund_txn=credit, original_txn=purchase, method="auto")
        Transaction.objects.filter(id=credit.id).update(
            category=purchase.category, category_source="refund"
        )

    with after_row_lock(link):
        counts = _run().counts
    assert (counts["removed"], counts["cleared"]) == (1, 0)
    assert not RefundLink.objects.filter(refund_txn=credit).exists()
    got = _fresh(credit)
    assert (got.category_id, got.category_source) == (purchase.category_id, "refund")

    counts = _run().counts
    assert (counts["removed"], counts["cleared"]) == (0, 1)
    got = _fresh(credit)
    assert (got.category_id, got.category_source) == (None, "")


def test_a_manual_link_to_a_purchase_the_lock_missed_waits_and_says_why(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A purchase linked by hand after the lock isn't held, so its category isn't copied:
    locking it then would take a debit after credits. A debug line names the two ids, and
    nothing about the rows. The next run holds the purchase and copies it."""
    card = _account()
    credit = _card_credit(card, flow_kind="income", flow_kind_locked=True)
    # On another account, so no candidate's purchases take it either.
    purchase = _purchase(_account(), merchant="Synth Chemist")

    def link() -> None:
        RefundLink.objects.create(refund_txn=credit, original_txn=purchase, method="manual")

    with (
        caplog.at_level(logging.DEBUG, logger="ledger.services.refunds"),
        after_row_lock(link),
    ):
        _run()
    lines = [r.getMessage() for r in caplog.records if "isn't locked" in r.getMessage()]
    assert lines == [f"refunds: purchase {purchase.id} of refund {credit.id} isn't locked"]
    assert [r.levelno for r in caplog.records if "isn't locked" in r.getMessage()] == [
        logging.DEBUG
    ]
    got = _fresh(credit)
    assert (got.category_id, got.category_source) == (None, "")

    caplog.clear()
    with caplog.at_level(logging.DEBUG, logger="ledger.services.refunds"):
        _run()
    assert "isn't locked" not in caplog.text
    got = _fresh(credit)
    assert (got.category_id, got.category_source) == (purchase.category_id, "refund")
    assert RefundLink.objects.get(refund_txn=credit).method == "manual"
