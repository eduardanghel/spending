"""The alerts stage: budget thresholds and large transactions, each queued once (spec S4.8)."""

from datetime import timedelta
from itertools import count
from typing import Any

import pytest
from django.core.exceptions import ImproperlyConfigured
from django.utils import timezone

from connections.models import Account, Connection, Institution
from insights.models import Budget
from insights.services.alerts import queue_alerts
from ledger.models import Category, FlowKind, Transaction
from ledger.pipeline import StageContext
from notify.models import Notification

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _pin_settings(settings: Any) -> None:
    settings.LARGE_TRANSACTION_MINOR = 25000
    settings.REPORTING_CURRENCY = "GBP"


_seq = count()


def _now() -> Any:
    return timezone.now()


def _account() -> Account:
    n = next(_seq)
    inst = Institution.objects.create(
        name=f"Synthetic Bank {n}", country="GB", connector_type="banksync"
    )
    conn = Connection.objects.create(institution=inst, status="active")
    return Account.objects.create(
        connection=conn, external_id=f"acc_{n}", name="Synthetic", type="current", currency="GBP"
    )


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
    return Transaction.objects.create(**_fields(account, amount, booked_on, **kw))


def _setup_budget(limit: int = 10000) -> tuple[Category, Account, Any]:
    today = timezone.localdate(_now())
    cat = Category.objects.create(name=f"Synthetic Cat {next(_seq)}")
    Budget.objects.create(category=cat, month=today.replace(day=1), limit=limit, currency="GBP")
    return cat, _account(), today


def _run(**ctx: Any) -> dict[str, int]:
    return queue_alerts(StageContext(**ctx), now=_now())


def _of(kind: str) -> Any:
    return Notification.objects.filter(type=kind)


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
