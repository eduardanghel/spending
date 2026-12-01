"""The alerts stage: budget thresholds and large transactions, each queued once (spec S4.8)."""

import datetime as dt
import json
from datetime import timedelta
from itertools import count
from typing import Any

import pytest
from django.core.exceptions import ImproperlyConfigured
from django.utils import timezone

from connections.models import Account
from insights.models import Budget
from insights.services.alerts import queue_alerts, queue_digests
from insights.stages import DigestsTask
from ledger.models import Category, FlowKind, Transaction
from ledger.pipeline import StageContext
from notify.domain.messages import render
from notify.models import Notification
from tests.factories import AccountFactory, BudgetFactory, CategoryFactory, TransactionFactory

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _pin_settings(settings: Any) -> None:
    settings.LARGE_TRANSACTION_MINOR = 25000
    settings.REPORTING_CURRENCY = "GBP"


_seq = count()


def _now() -> Any:
    return timezone.now()


def _account() -> Account:
    return AccountFactory.create(connection__institution__connector_type="banksync")


def _fields(account: Account, amount: int, booked_on: Any, **kw: Any) -> dict[str, Any]:
    fields: dict[str, Any] = {
        "account": account,
        "dedupe_hash": f"h-{next(_seq)}",
        "booked_on": booked_on,
        "amount": -amount,
        "currency": "GBP",
        "amount_reporting": -amount,
        "reporting_currency": "GBP",
        "merchant": "Synthetic Shop",
        "status": "booked",
        "flow_kind": FlowKind.SPEND,
    }
    fields.update(kw)
    return fields


def _txn(account: Account, amount: int, booked_on: Any, **kw: Any) -> Transaction:
    return TransactionFactory.create(**_fields(account, amount, booked_on, **kw))


def _setup_budget(limit: int = 10000) -> tuple[Category, Account, Any]:
    today = timezone.localdate(_now())
    cat = CategoryFactory.create()
    BudgetFactory.create(category=cat, month=today.replace(day=1), limit=limit, currency="GBP")
    return cat, _account(), today


def _run(**ctx: Any) -> dict[str, int]:
    return queue_alerts(StageContext(**ctx), now=_now())


def _of(kind: str) -> Any:
    return Notification.objects.filter(type=kind)


def test_removed_budget_does_not_alert() -> None:
    cat = CategoryFactory.create()
    acc = _account()
    today = timezone.localdate(_now())
    earlier = (today.replace(day=1) - dt.timedelta(days=1)).replace(day=1)
    BudgetFactory.create(category=cat, month=earlier, limit=100, currency="GBP")
    BudgetFactory.create(category=cat, month=today.replace(day=1), limit=None, currency="GBP")
    _txn(acc, 5000, today, category=cat)
    assert _run() == {"budget_80": 0, "budget_100": 0, "large": 0}


def test_80_and_100_once_each_per_month() -> None:
    cat, acc, today = _setup_budget()
    first = _txn(acc, 8000, today, category=cat)
    assert _run() == {"budget_80": 1, "budget_100": 0, "large": 0}
    assert _run()["budget_80"] == 0
    _txn(acc, 2500, today, category=cat)
    assert _run() == {"budget_80": 0, "budget_100": 1, "large": 0}
    assert _run() == {"budget_80": 0, "budget_100": 0, "large": 0}
    month = f"{today:%Y-%m}"
    keys = set(_of(Notification.Type.BUDGET_THRESHOLD).values_list("dedupe_key", flat=True))
    assert keys == {f"budget:{cat.pk}:{month}:80", f"budget:{cat.pk}:{month}:100"}
    note = _of(Notification.Type.BUDGET_THRESHOLD).get(dedupe_key=f"budget:{cat.pk}:{month}:100")
    assert note.payload == {
        "category_id": cat.pk,
        "month": month,
        "threshold": 100,
        "spent": 10500,
        "limit": 10000,
        "currency": "GBP",
    }
    assert first.merchant not in str(note.payload)


def test_both_thresholds_in_one_run() -> None:
    cat, acc, today = _setup_budget()
    _txn(acc, 12000, today, category=cat)
    assert _run() == {"budget_80": 1, "budget_100": 1, "large": 0}
    assert _of(Notification.Type.BUDGET_THRESHOLD).count() == 2


def test_rerun_adds_nothing() -> None:
    cat, acc, today = _setup_budget()
    _txn(acc, 12000, today, category=cat)
    _txn(acc, 30000, today)
    assert _run() == {"budget_80": 1, "budget_100": 1, "large": 1}
    ids = set(Notification.objects.values_list("pk", flat=True))
    assert _run() == {"budget_80": 0, "budget_100": 0, "large": 0}
    assert set(Notification.objects.values_list("pk", flat=True)) == ids
    assert Notification.objects.count() == 3


def test_large_new_row_once() -> None:
    acc = _account()
    today = timezone.localdate(_now())
    big = _txn(acc, 30000, today)
    _txn(acc, 24999, today)
    _txn(acc, 30000, today, status="pending")
    _txn(acc, 30000, today, flow_kind=FlowKind.INCOME)
    _txn(acc, 30000, today, amount_reporting=None, reporting_currency="")
    assert _run() == {"budget_80": 0, "budget_100": 0, "large": 1}
    assert _run()["large"] == 0
    note = _of(Notification.Type.LARGE_TRANSACTION).get()
    assert note.dedupe_key == f"large_txn:{big.pk}"
    assert note.payload == {"transaction_id": big.pk}


def test_large_alerts_respect_connection_scope() -> None:
    mine, other = _account(), _account()
    today = timezone.localdate(_now())
    _txn(mine, 30000, today)
    _txn(other, 30000, today)
    counts = _run(connection_ids=(mine.connection_id,))
    assert counts["large"] == 1
    assert _of(Notification.Type.LARGE_TRANSACTION).count() == 1


def test_backfill_queues_nothing() -> None:
    acc = _account()
    today = timezone.localdate(_now())
    Transaction.objects.bulk_create(
        Transaction(**_fields(acc, 50000, today - timedelta(days=30 + i % 336))) for i in range(500)
    )
    assert Transaction.objects.count() == 500
    assert _run() == {"budget_80": 0, "budget_100": 0, "large": 0}
    assert Notification.objects.count() == 0


def test_old_created_row_not_alerted() -> None:
    acc = _account()
    today = timezone.localdate(_now())
    old = _txn(acc, 30000, today)
    Transaction.objects.filter(pk=old.pk).update(created_at=_now() - timedelta(hours=25))
    assert _run()["large"] == 0
    fresh = _txn(acc, 30000, today - timedelta(days=7))
    _txn(acc, 30000, today - timedelta(days=8))
    assert _run()["large"] == 1
    assert _of(Notification.Type.LARGE_TRANSACTION).get().payload == {"transaction_id": fresh.pk}


def test_threshold_is_inclusive() -> None:
    acc = _account()
    today = timezone.localdate(_now())
    exact = _txn(acc, 25000, today)
    _txn(acc, 24999, today)
    assert _run()["large"] == 1
    assert _of(Notification.Type.LARGE_TRANSACTION).get().payload == {"transaction_id": exact.pk}


def test_positive_refund_alerts() -> None:
    acc = _account()
    today = timezone.localdate(_now())
    refund = _txn(acc, -30000, today, flow_kind=FlowKind.REFUND, amount_reporting=30000)
    assert _run()["large"] == 1
    assert _of(Notification.Type.LARGE_TRANSACTION).get().payload == {"transaction_id": refund.pk}


def test_budget_just_under_80_queues_nothing() -> None:
    cat, acc, today = _setup_budget()
    _txn(acc, 7999, today, category=cat)
    assert _run() == {"budget_80": 0, "budget_100": 0, "large": 0}
    assert Notification.objects.count() == 0


def test_row_booked_tomorrow_not_alerted() -> None:
    acc = _account()
    _txn(acc, 30000, timezone.localdate(_now()) + timedelta(days=1))
    assert _run()["large"] == 0


@pytest.mark.parametrize("raw", ["abc", "0", "-5", "", "1.5"])
def test_large_transaction_setting_rejects_bad_values(raw: str) -> None:
    from spending.settings import parse_large_transaction

    with pytest.raises(ImproperlyConfigured):
        parse_large_transaction(raw)


@pytest.mark.parametrize(("raw", "minor"), [("1", 1), ("25000", 25000), (" 500 ", 500)])
def test_large_transaction_setting_accepts_positive_ints(raw: str, minor: int) -> None:
    from spending.settings import parse_large_transaction

    assert parse_large_transaction(raw) == minor


SUNDAY = dt.date(2026, 11, 29)


def test_weekly_digest_local_sunday() -> None:
    acc = _account()
    _txn(acc, 1200, dt.date(2026, 11, 23))
    _txn(acc, 300, SUNDAY)
    _txn(acc, 999, dt.date(2026, 11, 22))  # the Sunday before: another week
    assert queue_digests(SUNDAY) == {"weekly": 1, "month_end": 0}
    note = Notification.objects.get(type=Notification.Type.WEEKLY_DIGEST)
    assert note.dedupe_key == "weekly:2026-W48"
    assert (note.payload["start"], note.payload["end"]) == ("2026-11-23", "2026-11-29")
    assert note.payload["spend"] == 1500
    assert queue_digests(SUNDAY) == {"weekly": 0, "month_end": 0}
    for day in range(23, 29):  # Monday to Saturday
        assert queue_digests(dt.date(2026, 11, day)) == {"weekly": 0, "month_end": 0}
    assert Notification.objects.count() == 1


def test_missed_sunday_is_skipped_not_sent_monday() -> None:
    assert queue_digests(dt.date(2026, 11, 30)) == {"weekly": 0, "month_end": 0}
    assert Notification.objects.count() == 0


def test_digests_task_uses_the_local_date(settings: Any) -> None:
    from unittest.mock import patch

    settings.TIME_ZONE = "Europe/London"
    _txn(_account(), 500, SUNDAY)
    # Sunday 23:30 UTC in summer is already Monday 00:30 in London: no digest.
    summer = dt.datetime(2026, 6, 28, 23, 30, tzinfo=dt.UTC)
    assert summer.isoweekday() == 7
    with patch("django.utils.timezone.now", return_value=summer):
        result = DigestsTask().run(StageContext())
    assert result.ok
    assert result.counts == {"weekly": 0, "month_end": 0}
    assert Notification.objects.count() == 0
    # Sunday 23:30 UTC in winter is still Sunday in London.
    winter = dt.datetime(2026, 11, 29, 23, 30, tzinfo=dt.UTC)
    with patch("django.utils.timezone.now", return_value=winter):
        result = DigestsTask().run(StageContext())
    assert result.counts == {"weekly": 1, "month_end": 0}
    assert Notification.objects.get().dedupe_key == "weekly:2026-W48"


def test_month_end_on_first_for_previous_month() -> None:
    cat, acc, _ = _setup_budget()
    Budget.objects.update(month=dt.date(2026, 11, 1))
    _txn(acc, 8000, dt.date(2026, 11, 10), category=cat)
    assert queue_digests(dt.date(2026, 12, 1)) == {"weekly": 0, "month_end": 1}
    note = Notification.objects.get(type=Notification.Type.MONTH_END)
    assert note.dedupe_key == "month_end:2026-11"
    assert note.payload["month"] == "2026-11"
    assert note.payload["top_categories"] == [[cat.pk, 8000]]
    assert note.payload["budgets"] == [
        {
            "category_id": cat.pk,
            "limit": 10000,
            "currency": "GBP",
            "spent": 8000,
            "percent": 80,
            "status": "ok",
        }
    ]
    assert queue_digests(dt.date(2026, 12, 1)) == {"weekly": 0, "month_end": 0}
    assert queue_digests(dt.date(2026, 12, 2)) == {"weekly": 0, "month_end": 0}


def test_month_end_across_new_year() -> None:
    assert queue_digests(dt.date(2027, 1, 1))["month_end"] == 1
    assert Notification.objects.get().dedupe_key == "month_end:2026-12"


def test_digest_payload_has_totals_no_merchants() -> None:
    acc = _account()
    shop = "Zyxwv Synthetic Merchant"
    kw = {"merchant": shop, "description": "Zyxwv private note"}
    _txn(acc, 4000, dt.date(2026, 11, 24), **kw)
    _txn(acc, 700, dt.date(2026, 11, 25), flow_kind=FlowKind.TRANSFER, **kw)
    _txn(acc, -9000, dt.date(2026, 11, 26), flow_kind=FlowKind.INCOME, **kw)
    _txn(acc, 100, dt.date(2026, 11, 27), amount_reporting=None, reporting_currency="", **kw)
    queue_digests(SUNDAY)
    weekly = Notification.objects.get(type=Notification.Type.WEEKLY_DIGEST).payload
    assert weekly == {
        "week": "2026-W48",
        "start": "2026-11-23",
        "end": "2026-11-29",
        "currency": "GBP",
        "spend": 4000,
        "income": 9000,
        "moved": {"transfer": -700, "debt_repayment": 0, "saving_investing": 0},
        "unconverted": 1,
    }
    queue_digests(dt.date(2026, 12, 1))
    month = Notification.objects.get(type=Notification.Type.MONTH_END).payload
    assert month["spend"] == 4000
    assert month["income"] == 9000
    assert month["unconverted"] == 1
    assert month["uncategorised"] == 1
    assert month["top_categories"] == [[None, 4000]]
    for payload in (weekly, month):
        text = json.dumps(payload)
        assert "Zyxwv" not in text


def test_month_end_counts_a_paired_move_into_savings() -> None:
    current = _account()
    savings = AccountFactory.create(type=Account.Type.SAVINGS)
    day = dt.date(2026, 11, 10)
    _txn(current, 60000, day, flow_kind=FlowKind.SAVING_INVESTING)
    _txn(savings, -60000, day, flow_kind=FlowKind.SAVING_INVESTING)
    queue_digests(dt.date(2026, 12, 1))
    note = Notification.objects.get(type=Notification.Type.MONTH_END)
    assert note.payload["saved"] == 60000
    assert note.payload["moved"]["saving_investing"] == 0
    assert render(note.type, note.payload).body == "Spent 0.00 GBP, saved 600.00 GBP"
