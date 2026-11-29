import datetime as dt

import pytest
from django.db import connection as db_connection
from django.test.utils import CaptureQueriesContext

from connections.models import Account, BalanceSnapshot, Connection, Institution
from insights.domain.networth import AccountMeta, SnapshotPoint, series
from insights.selectors import RANGES, net_worth

pytestmark = pytest.mark.django_db

START = dt.date(2026, 10, 10)
END = dt.date(2026, 10, 20)


def _account(name: str, type_: str, country: str, *, active: bool = True) -> Account:
    institution = Institution.objects.create(name=name, country=country, connector_type="file")
    connection = Connection.objects.create(institution=institution, status="active")
    return Account.objects.create(
        connection=connection,
        external_id=f"ext-{name}",
        name=name,
        type=type_,
        currency="GBP",
        is_active=active,
    )


def _snap(account: Account, as_of: dt.date, amount: int, *, converted: bool = True) -> None:
    if converted:
        BalanceSnapshot.objects.create(
            account=account,
            as_of=as_of,
            amount=amount,
            currency="GBP",
            amount_reporting=amount,
            reporting_currency="GBP",
        )
    else:
        BalanceSnapshot.objects.create(
            account=account, as_of=as_of, amount=amount, currency="EUR", amount_reporting=None
        )


def test_selector_matches_domain() -> None:
    current = _account("Cur", "current", "GB")
    card = _account("Card", "card", "GB")
    broker = _account("Brk", "broker", "US")
    closed = _account("Old", "savings", "")
    fx = _account("Fx", "savings", "DE")
    _snap(current, dt.date(2026, 10, 8), 100000)
    _snap(current, dt.date(2026, 10, 15), 120000)
    _snap(card, dt.date(2026, 10, 12), -20000)
    _snap(broker, dt.date(2026, 10, 10), 500000)
    _snap(closed, dt.date(2026, 10, 9), 7000)
    _snap(fx, dt.date(2026, 10, 11), 9000, converted=False)
    closed.is_active = False
    closed.save()

    points = [
        SnapshotPoint(current.id, dt.date(2026, 10, 8), 100000, "GBP"),
        SnapshotPoint(current.id, dt.date(2026, 10, 15), 120000, "GBP"),
        SnapshotPoint(card.id, dt.date(2026, 10, 12), -20000, "GBP"),
        SnapshotPoint(broker.id, dt.date(2026, 10, 10), 500000, "GBP"),
        SnapshotPoint(closed.id, dt.date(2026, 10, 9), 7000, "GBP"),
        SnapshotPoint(fx.id, dt.date(2026, 10, 11), None, ""),
    ]
    metas = [
        AccountMeta(current.id, "cash", "GB", True),
        AccountMeta(card.id, "cards", "GB", True),
        AccountMeta(broker.id, "investments", "US", True),
        AccountMeta(closed.id, "cash", "", False),
        AccountMeta(fx.id, "cash", "DE", True),
    ]
    expected = series(points, metas, start=START, end=END, currency="GBP")

    with CaptureQueriesContext(db_connection) as ctx:
        result = net_worth(START, END)
    assert result == expected
    assert len(ctx) == 2
    assert result[-1].unconverted == 1


def test_account_ids_filter() -> None:
    a = _account("A", "current", "GB")
    b = _account("B", "current", "GB")
    _snap(a, START, 100)
    _snap(b, START, 200)
    assert net_worth(START, START, account_ids=[a.id])[0].total == 100


def test_points_before_start_seed_carry_forward() -> None:
    account = _account("Cur", "current", "GB")
    _snap(account, START - dt.timedelta(days=10), 4200)
    result = net_worth(START, END, account_ids=[account.id])
    assert [d.total for d in result] == [4200] * 11


def test_ranges() -> None:
    assert RANGES == {"1m": 30, "3m": 91, "1y": 365, "all": None}


def test_inactive_account_with_snapshot_after_end_keeps_counting() -> None:
    account = _account("Old", "savings", "GB", active=False)
    _snap(account, dt.date(2026, 1, 1), 100)
    _snap(account, dt.date(2026, 1, 30), 50)
    result = net_worth(dt.date(2026, 1, 1), dt.date(2026, 1, 5), account_ids=[account.id])
    assert [d.total for d in result] == [100] * 5
