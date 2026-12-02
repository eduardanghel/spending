"""The flow-kind stage (spec S4.6, S4.7): kinds, review reasons, investing names, scoping."""

import re
from collections.abc import Callable
from datetime import date
from decimal import Decimal
from typing import Any

import pytest
from django.db import connection as db_connection
from django.test.utils import CaptureQueriesContext

from connections.models import Account, Institution
from ledger.models import Category, Rule, Transaction, TransferPair
from ledger.pipeline import StageContext
from ledger.services.categorise import categorise_window
from ledger.services.flow import classify_window
from ledger.stages import FlowKindStage, TransfersStage
from tests.factories import (
    AccountFactory,
    ConnectionFactory,
    InstitutionFactory,
    RuleFactory,
    TransactionFactory,
    TransferPairFactory,
)
from tests.rowlocks import DEBITS_FIRST_LOCK, row_locks, rows_locked_by, rows_updated_by

pytestmark = pytest.mark.django_db

DAY = date(2026, 11, 10)
Make = Callable[..., Transaction]


def _institution(name: str | None = None, **kw: Any) -> Institution:
    if name is not None:
        kw["name"] = name
    return InstitutionFactory.create(**kw)


def _account(institution: Institution | None = None, **kw: Any) -> Account:
    connection = ConnectionFactory.create(institution=institution or _institution())
    return AccountFactory.create(connection=connection, **kw)


def _txn(account: Account, amount: int, booked_on: date = DAY, **kw: Any) -> Transaction:
    return TransactionFactory.create(account=account, amount=amount, booked_on=booked_on, **kw)


def _fresh(row: Transaction) -> Transaction:
    return Transaction.objects.get(id=row.id)


def _run(**kw: Any) -> Any:
    return classify_window(StageContext(**kw))


def _pair(out: Transaction, into: Transaction, method: str = "auto") -> None:
    TransferPairFactory.create(out_txn=out, in_txn=into, method=method, confidence=Decimal("0.9"))


def test_plain_rows_get_spend_and_income() -> None:
    a = _account()
    spend, income = _txn(a, -500), _txn(a, 700)
    result = _run()
    assert (_fresh(spend).flow_kind, _fresh(income).flow_kind) == ("spend", "income")
    assert result.ok
    assert result.counts == {"spend": 1, "income": 1, "classified": 2, "changed": 2, "unmatched": 0}


def test_locked_row_kept() -> None:
    a = _account()
    row = _txn(a, -500, flow_kind="transfer", flow_kind_locked=True)
    _run()
    assert _fresh(row).flow_kind == "transfer"


def test_pending_rows_unclassified() -> None:
    a = _account()
    row = _txn(a, -500, status="pending")
    _run()
    assert _fresh(row).flow_kind == ""


def test_both_legs_of_a_pair_share_kind() -> None:
    cur, card = _account(), _account(type="card")
    out, into = _txn(cur, -5000), _txn(card, 5000)
    _pair(out, into)
    _run()
    assert _fresh(out).flow_kind == _fresh(into).flow_kind == "debt_repayment"


def test_manual_pair_legs_get_pair_kind() -> None:
    cur, sav = _account(), _account(type="savings")
    out, into = _txn(cur, -5000), _txn(sav, 5000)
    _pair(out, into, "manual")
    _run()
    assert _fresh(out).flow_kind == _fresh(into).flow_kind == "saving_investing"


def test_rerun_is_idempotent() -> None:
    a = _account()
    row = _txn(a, 500, flow_hint="transfer")
    _run()
    first = _fresh(row)
    result = _run()
    second = _fresh(row)
    assert second.updated_at == first.updated_at
    assert result.counts["changed"] == 0
    assert result.counts["classified"] == 1
    assert result.counts["unmatched"] == 1


def test_hint_only_change_reclassifies() -> None:
    a = _account()
    row = _txn(a, -500)
    _run()
    assert _fresh(row).flow_kind == "spend"
    Transaction.objects.filter(id=row.id).update(flow_hint="fee")
    _run()
    assert _fresh(row).flow_kind == "fee"


def test_unmatched_sets_reason_and_review() -> None:
    a = _account()
    row = _txn(a, 500, flow_hint="transfer")
    result = _run()
    got = _fresh(row)
    assert (got.flow_kind, got.review_reason, got.needs_review) == (
        "income",
        "transfer_unmatched",
        True,
    )
    assert result.counts["unmatched"] == 1


def test_unmatched_reason_cleared_once_paired() -> None:
    cur, other = _account(), _account()
    into = _txn(cur, 500, flow_hint="transfer")
    _run()
    assert _fresh(into).review_reason == "transfer_unmatched"
    out = _txn(other, -500)
    _pair(out, into)
    _run()
    got = _fresh(into)
    assert (got.flow_kind, got.review_reason, got.needs_review) == ("transfer", "", False)


def test_never_overwrites_ambiguous_reason() -> None:
    a = _account()
    row = _txn(a, 500, flow_hint="transfer", review_reason="transfer_ambiguous", needs_review=True)
    _run()
    got = _fresh(row)
    assert got.flow_kind == "income"
    assert (got.review_reason, got.needs_review) == ("transfer_ambiguous", True)


def test_other_review_state_untouched() -> None:
    a = _account()
    row = _txn(a, -500, needs_review=True)
    _run()
    assert _fresh(row).needs_review is True


def test_window_and_blank_kind_anywhere() -> None:
    a = _account()
    old_done = _txn(a, -100, date(2026, 1, 1), flow_kind="income")  # outside window, has a kind
    old_blank = _txn(a, -100, date(2026, 1, 2))  # outside window, blank kind
    inside = _txn(a, -100, DAY, flow_kind="income")
    _run(since=date(2026, 11, 1), until=date(2026, 11, 30))
    assert _fresh(old_done).flow_kind == "income"
    assert _fresh(old_blank).flow_kind == "spend"
    assert _fresh(inside).flow_kind == "spend"


def test_connection_scoping() -> None:
    mine, theirs = _account(), _account()
    a, b = _txn(mine, -100), _txn(theirs, -100)
    _run(connection_ids=[mine.connection_id])
    assert _fresh(a).flow_kind == "spend"
    assert _fresh(b).flow_kind == ""


def test_descriptor_falls_back_to_merchant() -> None:
    _account(_institution("Quillfeather"), type="broker")
    a = _account()
    by_merchant = _txn(a, -100, merchant="Quillfeather")
    by_description = _txn(a, -100, merchant="x", description="to Quillfeather ltd")
    _run()
    assert _fresh(by_merchant).flow_kind == "saving_investing"
    assert _fresh(by_description).flow_kind == "saving_investing"


def test_bank_with_savings_and_current_is_not_investing() -> None:
    bank = _institution("Mossgate")
    _account(bank, type="savings")
    _account(bank, type="current")
    row = _txn(_account(), -100, description="Mossgate payment")
    _run()
    assert _fresh(row).flow_kind == "spend"


def test_own_institution_name_is_not_investing() -> None:
    broker = _institution("Quillfeather")
    acc = _account(broker, type="broker")
    row = _txn(acc, -100, description="Quillfeather fee run")
    _run()
    assert _fresh(row).flow_kind == "spend"


def test_broker_only_institution_is_investing() -> None:
    inst = _institution("Quillfeather")
    _account(inst, type="broker")
    _account(inst, type="pension")
    row = _txn(_account(), -100, description="Quillfeather top up")
    _run()
    assert _fresh(row).flow_kind == "saving_investing"


def test_institution_without_active_accounts_is_not_investing() -> None:
    _institution("Emptyname")
    inactive = _institution("Dormantname")
    _account(inactive, type="broker", is_active=False)
    a = _account()
    r1 = _txn(a, -100, description="Emptyname")
    r2 = _txn(a, -100, description="Dormantname")
    _run()
    assert (_fresh(r1).flow_kind, _fresh(r2).flow_kind) == ("spend", "spend")


def test_marked_institution_is_investing() -> None:
    _institution("Alphaname", is_investing=True)
    marked_card = _institution("Betaname", is_investing=True)
    _account(marked_card, type="card")
    a = _account()
    r1 = _txn(a, -100, description="Alphaname")
    r2 = _txn(a, -100, description="Betaname")
    _run()
    assert (_fresh(r1).flow_kind, _fresh(r2).flow_kind) == ("saving_investing",) * 2


def test_query_count_is_bounded() -> None:
    a = _account()
    for i in range(8):
        _txn(a, -100 - i)
    with CaptureQueriesContext(db_connection) as ctx:
        _run()
    first = len(ctx)
    for i in range(8):
        _txn(a, -900 - i, flow_hint="fee")
    with CaptureQueriesContext(db_connection) as ctx:
        _run()
    assert len(ctx) <= first + 2  # more rows cost at most a couple of grouped writes
    assert len(ctx) <= 15


def test_stage_wrapper() -> None:
    a = _account()
    _txn(a, -100)
    result = FlowKindStage().run(StageContext())
    assert result.name == "flow_kind"
    assert result.counts["classified"] == 1


def _converted(account: Account, amount: int, booked_on: date) -> Transaction:
    return _txn(
        account,
        amount,
        booked_on,
        reporting_currency="GBP",
        amount_reporting=amount,
        fx_source="none",
    )


def test_windowed_run_reclassifies_the_leg_outside_the_window() -> None:
    cur, card = _account(), _account(type="card")
    out = _converted(cur, -5000, date(2026, 11, 11))
    into = _converted(card, 5000, date(2026, 11, 12))
    _run()  # an earlier full run: both legs by sign
    assert _fresh(out).flow_kind == "spend"
    ctx = StageContext(since=date(2026, 11, 12), until=date(2026, 11, 12))
    TransfersStage().run(ctx)
    FlowKindStage().run(ctx)
    assert _fresh(out).flow_kind == _fresh(into).flow_kind == "debt_repayment"


def test_windowed_run_reverts_the_outside_leg_when_a_pair_is_removed() -> None:
    cur, card = _account(), _account(type="card")
    out = _converted(cur, -5000, date(2026, 11, 11))
    into = _converted(card, 5000, date(2026, 11, 12))
    full = StageContext()
    TransfersStage().run(full)
    FlowKindStage().run(full)
    assert _fresh(out).flow_kind == "debt_repayment"
    Transaction.objects.filter(id=into.id).update(amount=4000, amount_reporting=4000)
    ctx = StageContext(since=date(2026, 11, 12), until=date(2026, 11, 12))
    TransfersStage().run(ctx)
    FlowKindStage().run(ctx)
    assert not TransferPair.objects.exists()
    assert _fresh(out).flow_kind == "spend"


def test_row_locked_during_the_run_is_not_overwritten(monkeypatch: pytest.MonkeyPatch) -> None:
    from ledger.services import flow

    a = _account()
    row = _txn(a, -500)
    real = flow._investing_names

    def lock_then_names() -> dict[int, str]:
        Transaction.objects.filter(id=row.id).update(flow_kind="transfer", flow_kind_locked=True)
        return real()

    monkeypatch.setattr(flow, "_investing_names", lock_then_names)
    _run()
    assert _fresh(row).flow_kind == "transfer"


def _kind_rule(merchant: str, kind: str = "saving_investing") -> Rule:
    return RuleFactory.create(match_merchant_exact=merchant, set_flow_kind=kind)


def test_flow_stage_applies_rule_kind() -> None:
    a = _account()
    row = _txn(a, -5000, merchant="Synthetic Top Up")
    _kind_rule("synthetic top up")
    _run()
    fresh = _fresh(row)
    assert (fresh.flow_kind, fresh.needs_review, fresh.review_reason) == (
        "saving_investing",
        False,
        "",
    )


def test_rule_kind_does_not_override_a_pair() -> None:
    cur, sav = _account(), _account(type="savings")
    out, into = _txn(cur, -500, merchant="Synthetic Move"), _txn(sav, 500)
    _pair(out, into)
    _kind_rule("synthetic move", "spend")
    _run()
    assert _fresh(out).flow_kind == "saving_investing"


def test_rule_kind_clears_a_flagged_transfer_unmatched() -> None:
    a = _account()
    row = _txn(a, -500, merchant="Synthetic Move", flow_hint="transfer")
    _run()
    flagged = _fresh(row)
    assert (flagged.review_reason, flagged.needs_review) == ("transfer_unmatched", True)
    _kind_rule("synthetic move")
    _run()
    fresh = _fresh(row)
    assert (fresh.flow_kind, fresh.review_reason, fresh.needs_review) == (
        "saving_investing",
        "",
        False,
    )


def test_rule_kind_then_categorise_clears_the_category() -> None:
    a = _account()
    cat = Category.objects.get(parent__name="Groceries", name="Supermarket")
    row = _txn(a, -500, merchant="Synthetic Shop", category=cat, category_source="model")
    _run()
    assert _fresh(row).flow_kind == "spend"
    _kind_rule("synthetic shop")
    _run()
    categorise_window(StageContext())
    fresh = _fresh(row)
    assert (fresh.flow_kind, fresh.category_id, fresh.category_source) == (
        "saving_investing",
        None,
        "",
    )


@pytest.mark.django_db(transaction=True)
def test_pairing_committed_mid_run_keeps_its_transfer_kind(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import threading

    import ledger.services.flow as stage
    from ledger.services import review

    # Blank kinds, so the stage's read says spend and income and it means to write both.
    out = _txn(_account(), -500, flow_kind="")
    into = _txn(_account(), 500, flow_kind="")
    paired = threading.Event()
    failures: list[BaseException] = []

    def pair() -> None:
        try:
            review.pair_with(out.id, into.id, require_pending=False)
            paired.set()
        except BaseException as exc:  # reported by the main thread
            failures.append(exc)
        finally:
            db_connection.close()

    from ledger.domain.flow import classify as real

    pairer = threading.Thread(target=pair)

    def classify_after_pairing(*args: Any, **kwargs: Any) -> Any:
        if not pairer.is_alive() and not paired.is_set() and not failures:
            # The stage has read the rows and their (missing) pairs. Eddie pairs them now,
            # from his own connection, and waits for nothing the stage holds.
            pairer.start()
            paired.wait(2)
        return real(*args, **kwargs)

    monkeypatch.setattr(stage, "classify", classify_after_pairing)
    _run()
    pairer.join(5)
    assert not failures
    assert paired.is_set()
    assert (_fresh(out).flow_kind, _fresh(into).flow_kind) == ("transfer", "transfer")


# --- lock order (#348) ----------------------------------------------------------------------


def test_the_stage_writes_only_rows_its_ordered_lock_took() -> None:
    """Its updates run after the lock and name only rows the lock took, so they never wait
    for a row: none can take one out of the order `ledger.locking` sets."""
    a = _account()
    debit = _txn(a, -500, flow_kind="income")
    credit = _txn(a, 700, flow_kind="spend")
    _txn(a, -300, flow_kind="spend")  # already right: neither locked nor written

    with CaptureQueriesContext(db_connection) as ctx:
        assert _run().counts["changed"] == 2

    [lock] = row_locks(ctx.captured_queries)
    assert re.search(DEBITS_FIRST_LOCK, lock), lock
    held = rows_locked_by(lock)
    assert held == {debit.id, credit.id}
    sqls = [q["sql"] for q in ctx.captured_queries]
    updates = [ids for sql in sqls if (ids := rows_updated_by(sql)) is not None]
    assert updates, "the stage wrote nothing"
    assert set().union(*updates) == held
    assert sqls.index(lock) < min(i for i, sql in enumerate(sqls) if rows_updated_by(sql))
