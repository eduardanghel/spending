"""The subscriptions stage: upserts, statuses, scoping and idempotence (spec S4.6)."""

from datetime import date, timedelta
from itertools import count
from typing import Any

import pytest
from django.forms.models import model_to_dict

from connections.models import Account, Connection, Institution
from insights.models import Subscription
from insights.services.subscriptions import refresh_subscriptions
from insights.stages import SubscriptionsStage
from ledger.models import FlowKind, Transaction
from ledger.pipeline import StageContext
from ops import stages

pytestmark = pytest.mark.django_db

TODAY = date(2026, 11, 29)
_seq = count()


def _account() -> Account:
    n = next(_seq)
    inst = Institution.objects.create(
        name=f"Synthetic Bank {n}", country="GB", connector_type="banksync"
    )
    conn = Connection.objects.create(institution=inst, status="active")
    return Account.objects.create(
        connection=conn, external_id=f"acc_{n}", name="Synthetic", type="current", currency="GBP"
    )


def _charge(
    account: Account, day: date, amount: int, merchant: str = "Streamflix", **kw: Any
) -> Transaction:
    fields: dict[str, Any] = {
        "account": account,
        "dedupe_hash": f"h-{next(_seq)}",
        "booked_on": day,
        "amount": -amount,
        "currency": "GBP",
        "merchant": merchant,
        "status": "booked",
        "flow_kind": FlowKind.SPEND,
    }
    fields.update(kw)
    return Transaction.objects.create(**fields)


def _monthly(
    account: Account, last: date, n: int = 4, amount: int = 1000, merchant: str = "Streamflix"
) -> list[Transaction]:
    return [_charge(account, last - timedelta(days=30 * i), amount, merchant) for i in range(n)]


def _run(today: date = TODAY, **ctx: Any) -> dict[str, int]:
    return dict(refresh_subscriptions(StageContext(**ctx), today=today).counts)


def _snapshot() -> list[dict[str, Any]]:
    return [model_to_dict(s) for s in Subscription.objects.order_by("id")]


def test_creates_new_series() -> None:
    acc = _account()
    _monthly(acc, date(2026, 11, 20))
    counts = _run()
    assert counts == {
        "series": 1,
        "created": 1,
        "updated": 0,
        "price_rises": 0,
        "ended": 0,
        "revived": 0,
    }
    sub = Subscription.objects.get()
    assert (sub.merchant, sub.interval_days, sub.currency) == ("streamflix", 30, "GBP")
    assert (sub.status, sub.typical_amount) == ("new", 1000)
    assert sub.last_seen == date(2026, 11, 20)
    assert sub.first_seen == date(2026, 8, 22)
    assert sub.account == acc
    assert (sub.previous_amount, sub.price_rise_on, sub.price_rise_pending) == (None, None, False)


def test_rerun_idempotent() -> None:
    _monthly(_account(), date(2026, 11, 20))
    _run()
    Subscription.objects.update(status="active")
    before = _snapshot()
    counts = _run()
    assert counts == {
        "series": 1,
        "created": 0,
        "updated": 0,
        "price_rises": 0,
        "ended": 0,
        "revived": 0,
    }
    assert _snapshot() == before


def test_price_rise_sets_pending_on_active() -> None:
    acc = _account()
    _monthly(acc, date(2026, 10, 20), n=3)
    _run(date(2026, 10, 21))
    Subscription.objects.update(status="active")
    _charge(acc, date(2026, 11, 19), 1080)
    counts = _run(TODAY)
    assert counts["price_rises"] == 1
    assert counts["updated"] == 1
    sub = Subscription.objects.get()
    assert sub.price_rise_pending is True
    assert (sub.previous_amount, sub.price_rise_on) == (1000, date(2026, 11, 19))
    assert sub.last_seen == date(2026, 11, 19)
    # A rerun does not flag the same rise twice, and writes nothing.
    before = _snapshot()
    counts = _run(TODAY)
    assert (counts["price_rises"], counts["updated"]) == (0, 0)
    assert _snapshot() == before


def test_confirmed_rise_not_flagged_again_but_a_later_rise_is() -> None:
    acc = _account()
    _monthly(acc, date(2026, 9, 21), n=3)
    _run(date(2026, 9, 22))
    Subscription.objects.update(status="active")
    _charge(acc, date(2026, 10, 21), 1080)
    assert _run(date(2026, 10, 22))["price_rises"] == 1
    # Eddie confirms the new price.
    Subscription.objects.update(price_rise_pending=False, typical_amount=1080)
    # The second charge at the new price is still above the old baseline, but it is the
    # same rise, so it is not flagged again.
    _charge(acc, date(2026, 11, 20), 1080)
    counts = _run(date(2026, 11, 21))
    assert counts["price_rises"] == 0
    sub = Subscription.objects.get()
    assert sub.price_rise_pending is False
    assert (sub.previous_amount, sub.price_rise_on) == (1000, date(2026, 10, 21))
    # Once 1080 is the baseline, a rise to 1150 is a new one and is flagged.
    _charge(acc, date(2026, 12, 20), 1080)
    _charge(acc, date(2027, 1, 19), 1080)
    assert _run(date(2027, 1, 20))["price_rises"] == 0
    _charge(acc, date(2027, 2, 18), 1150)
    counts = _run(date(2027, 2, 19))
    assert counts["price_rises"] == 1
    sub = Subscription.objects.get()
    assert sub.price_rise_pending is True
    assert (sub.previous_amount, sub.price_rise_on) == (1080, date(2027, 2, 18))


def test_price_rise_not_flagged_on_new() -> None:
    acc = _account()
    _monthly(acc, date(2026, 10, 20), n=3)
    _run(date(2026, 10, 21))
    _charge(acc, date(2026, 11, 19), 1080)
    counts = _run(TODAY)
    assert (counts["price_rises"], counts["updated"]) == (0, 1)
    sub = Subscription.objects.get()
    assert (sub.status, sub.price_rise_pending) == ("new", False)
    # The rise is recorded, unflagged, so confirming the series does not raise it later.
    assert (sub.previous_amount, sub.price_rise_on) == (1000, date(2026, 11, 19))
    Subscription.objects.update(status="active")
    before = _snapshot()
    counts = _run(TODAY)
    assert (counts["price_rises"], counts["updated"]) == (0, 0)
    assert _snapshot() == before


def test_dismissed_never_flagged_or_revived() -> None:
    acc = _account()
    _monthly(acc, date(2026, 10, 20), n=3)
    _run(date(2026, 10, 21))
    Subscription.objects.update(status="dismissed")
    before = _snapshot()
    _charge(acc, date(2026, 11, 19), 1080)
    counts = _run(TODAY)
    assert counts["series"] == 1
    assert (counts["created"], counts["updated"], counts["price_rises"]) == (0, 0, 0)
    assert (counts["ended"], counts["revived"]) == (0, 0)
    assert _snapshot() == before
    # Long after the charges stop it is still left alone.
    assert _run(date(2027, 6, 1))["ended"] == 0
    assert _snapshot() == before


def test_ended_then_revived_as_new() -> None:
    acc = _account()
    _monthly(acc, date(2026, 5, 1), n=3)
    _run(date(2026, 5, 2))
    Subscription.objects.update(
        status="ended", price_rise_pending=True, previous_amount=900, price_rise_on=date(2026, 5, 1)
    )
    _monthly(acc, date(2026, 11, 20), n=3)
    counts = _run(TODAY)
    assert counts["revived"] == 1
    sub = Subscription.objects.get()
    assert sub.status == "new"
    assert sub.last_seen == date(2026, 11, 20)
    assert (sub.previous_amount, sub.price_rise_on, sub.price_rise_pending) == (None, None, False)
    assert _run(TODAY)["revived"] == 0


def test_ended_after_long_history_revived_by_newer_shorter_chain() -> None:
    # Four charges that stopped, then three on a new account months later. The newer chain
    # is shorter but still running, so it revives the series.
    old, new = _account(), _account()
    _monthly(old, date(2026, 5, 1), n=4)
    _run(date(2026, 5, 2))
    Subscription.objects.update(status="ended")
    _monthly(new, date(2026, 11, 20), n=3)
    counts = _run(TODAY)
    assert counts["revived"] == 1
    sub = Subscription.objects.get()
    assert (sub.status, sub.last_seen) == ("new", date(2026, 11, 20))
    assert sub.first_seen == date(2026, 9, 21)
    assert sub.account == new


def test_ended_stays_ended_without_newer_charges() -> None:
    _monthly(_account(), date(2026, 5, 1), n=3)
    _run(date(2026, 5, 2))
    Subscription.objects.update(status="ended")
    before = _snapshot()
    counts = _run(TODAY)
    assert (counts["revived"], counts["created"], counts["updated"]) == (0, 0, 0)
    assert _snapshot() == before


def test_transfer_rows_ignored() -> None:
    acc = _account()
    for row in _monthly(acc, date(2026, 11, 20)):
        Transaction.objects.filter(pk=row.pk).update(flow_kind=FlowKind.TRANSFER)
    assert _run()["series"] == 0
    assert Subscription.objects.count() == 0


def test_repayments_credits_pending_and_unnamed_rows_ignored() -> None:
    acc = _account()
    for i in range(4):
        day = date(2026, 11, 20) - timedelta(days=30 * i)
        _charge(acc, day, 1000, flow_kind=FlowKind.DEBT_REPAYMENT)
        _charge(acc, day, -1000)  # a positive-amount spend row
        _charge(acc, day, 1000, status="pending")
        _charge(acc, day, 1000, merchant="")
    assert _run()["series"] == 0
    assert Subscription.objects.count() == 0


def test_scoped_run_ignores_out_of_scope_group() -> None:
    a, b = _account(), _account()
    _monthly(a, date(2026, 11, 20), merchant="Alpha Video")
    _monthly(b, date(2026, 11, 21), merchant="Beta Music")
    counts = _run(connection_ids=(a.connection_id,))
    assert (counts["series"], counts["created"]) == (1, 1)
    assert list(Subscription.objects.values_list("merchant", flat=True)) == ["alpha video"]


def test_scoped_run_leaves_overdue_out_of_scope_subscription_alone() -> None:
    a, b = _account(), _account()
    _monthly(a, date(2026, 11, 20), merchant="Alpha Video")
    _monthly(b, date(2026, 8, 1), merchant="Beta Music")
    _run(date(2026, 8, 2))
    assert list(Subscription.objects.values_list("merchant", "status")) == [("beta music", "new")]
    counts = _run(connection_ids=(a.connection_id,))
    assert (counts["created"], counts["ended"]) == (1, 0)
    assert Subscription.objects.get(merchant="beta music").status == "new"


def test_scoped_run_uses_whole_history_of_in_scope_group() -> None:
    acc = _account()
    _monthly(acc, date(2026, 11, 20))
    counts = _run(since=date(2026, 11, 20))
    assert (counts["series"], counts["created"]) == (1, 1)
    assert Subscription.objects.get().first_seen == date(2026, 8, 22)


def test_series_across_two_accounts_uses_newest_row_account() -> None:
    old, new = _account(), _account()
    _charge(old, date(2026, 9, 21), 1000)
    _charge(old, date(2026, 10, 21), 1000)
    _charge(new, date(2026, 11, 20), 1000)
    _run()
    assert Subscription.objects.get().account == new


def test_already_overdue_history_creates_nothing() -> None:
    _monthly(_account(), date(2026, 5, 1))
    counts = _run()
    assert (counts["series"], counts["created"], counts["ended"]) == (1, 0, 0)
    assert Subscription.objects.count() == 0


def test_ended_after_two_missed_charges_in_unbounded_run() -> None:
    _monthly(_account(), date(2026, 10, 20), n=3)
    _run(date(2026, 10, 21))
    assert Subscription.objects.get().status == "new"
    assert _run(date(2026, 12, 20))["ended"] == 0  # 61 days: one missed charge so far
    counts = _run(date(2026, 12, 25))  # 66 days > 2 * 30 + 3
    assert counts["ended"] == 1
    assert Subscription.objects.get().status == "ended"
    assert _run(date(2026, 12, 25))["ended"] == 0


def test_merchant_spacing_and_case_fold_into_one_series() -> None:
    acc = _account()
    _charge(acc, date(2026, 9, 21), 1000, "Streamflix")
    _charge(acc, date(2026, 10, 21), 1000, "  STREAMFLIX ")
    _charge(acc, date(2026, 11, 20), 1000, "streamflix")
    assert _run()["created"] == 1
    assert Subscription.objects.count() == 1


def test_stage_runs_for_today_and_is_in_both_lists() -> None:
    _monthly(_account(), date(2026, 11, 20))
    result = SubscriptionsStage().run(StageContext())
    assert result.name == "subscriptions"
    assert result.ok is True
    # Sync order from the M4 spec: categorise, then refunds, then subscriptions.
    assert [s.name for s in stages.SYNC_STAGES].index("subscriptions") == (
        [s.name for s in stages.SYNC_STAGES].index("refunds") + 1
    )
    daily = [t.name for t in stages.DAILY_TASKS]
    assert daily[daily.index("valuation_reminders") + 1] == "subscriptions"
