from datetime import date
from decimal import Decimal
from itertools import count
from typing import Any

import pytest
from django.test import override_settings

from connections.models import Account, BalanceSnapshot, Connection, Institution
from ledger.models import Transaction
from ledger.selectors import reconcile

pytestmark = pytest.mark.django_db

START = date(2010, 3, 1)
END = date(2010, 3, 31)
_seq = count()


def _account(
    *, currency: str = "GBP", active: bool = True, status: str = "active", name: str = "Main"
) -> Account:
    n = next(_seq)
    institution = Institution.objects.create(
        name=f"Synthetic Bank {n:03d}", country="GB", connector_type="manual"
    )
    connection = Connection.objects.create(institution=institution, status=status)
    return Account.objects.create(
        connection=connection,
        external_id=f"acc-{n}",
        name=name,
        type="current",
        currency=currency,
        is_active=active,
    )


def _txn(account: Account, on: date, amount: int, **extra: Any) -> Transaction:
    fields: dict[str, Any] = {
        "account": account,
        "dedupe_hash": f"h-{next(_seq)}",
        "booked_on": on,
        "amount": amount,
        "currency": account.currency,
        "amount_reporting": amount,
        "reporting_currency": "GBP",
        "flow_kind": "spend" if amount < 0 else "income",
        "status": "booked",
    }
    fields.update(extra)
    if (
        fields["amount_reporting"] is not None
        and fields["currency"] != fields["reporting_currency"]
    ):
        fields.update(fx_rate=Decimal(1), fx_source="ecb")
    return Transaction.objects.create(**fields)


def _snap(account: Account, as_of: date, amount: int) -> None:
    BalanceSnapshot.objects.create(
        account=account, as_of=as_of, amount=amount, currency=account.currency
    )


def test_overall_equals_sum_of_accounts() -> None:
    a = _account()
    b = _account(currency="EUR")
    _txn(a, date(2010, 3, 2), -1000)
    _txn(a, date(2010, 3, 3), 5000, flow_kind="income")
    _txn(a, date(2010, 3, 4), -700, flow_kind="transfer", needs_review=True)
    _txn(a, date(2010, 3, 5), -300, status="pending")
    _txn(b, date(2010, 3, 6), -200, amount_reporting=None, reporting_currency="")
    _txn(b, date(2010, 3, 7), -450)
    _txn(b, date(2010, 3, 8), 900, flow_kind="saving_investing")
    result = reconcile(START, END)
    assert len(result.accounts) == 2
    per = [r.totals for r in result.accounts]
    assert result.overall.spend == sum(t.spend for t in per) == 1450
    assert result.overall.income == sum(t.income for t in per) == 5000
    for key in result.overall.moved:
        assert result.overall.moved[key] == sum(t.moved[key] for t in per)
    assert result.overall.unconverted == sum(t.unconverted for t in per) == 1
    assert result.overall.pending_excluded == sum(t.pending_excluded for t in per) == 1
    assert result.overall.needs_review == sum(t.needs_review for t in per) == 1
    assert result.overall.moved["transfer"] == -700


def test_drift_zero_when_balances_agree() -> None:
    acc = _account()
    _snap(acc, date(2010, 2, 28), 10000)
    _txn(acc, date(2010, 3, 5), -1500)
    _snap(acc, date(2010, 3, 12), 8500)
    r = reconcile(START, END).accounts[0]
    assert r.opening == (date(2010, 2, 28), 10000)
    assert r.closing == (date(2010, 3, 12), 8500)
    assert r.drift == 0
    assert r.native_net == -1500


def test_drift_reported_when_not() -> None:
    acc = _account()
    _snap(acc, date(2010, 2, 28), 10000)
    _txn(acc, date(2010, 3, 5), -1500)
    _snap(acc, date(2010, 3, 12), 8000)
    assert reconcile(START, END).accounts[0].drift == -500


def test_drift_counts_rows_between_snapshots_outside_the_range() -> None:
    acc = _account()
    _snap(acc, date(2010, 2, 20), 10000)
    _txn(acc, date(2010, 2, 25), -400)  # outside the range, between snapshots
    _txn(acc, date(2010, 3, 5), -100)
    _txn(acc, date(2010, 2, 20), -999)  # on the opening day: already in the balance
    _txn(acc, date(2010, 3, 5), -50, status="pending")
    _snap(acc, date(2010, 3, 10), 9500)
    r = reconcile(START, END).accounts[0]
    assert r.drift == 0
    assert r.native_net == -100


def test_no_snapshots_means_no_drift() -> None:
    acc = _account()
    _txn(acc, date(2010, 3, 5), -1500)
    r = reconcile(START, END).accounts[0]
    assert (r.opening, r.closing, r.drift) == (None, None, None)
    _snap(acc, date(2010, 3, 12), 8000)
    r = reconcile(START, END).accounts[0]
    assert r.opening == r.closing == (date(2010, 3, 12), 8000)
    assert r.drift == 0


def test_opening_is_first_in_range_when_none_before() -> None:
    acc = _account()
    _snap(acc, date(2010, 3, 3), 5000)
    _snap(acc, date(2010, 3, 9), 4000)
    _snap(acc, date(2010, 4, 2), 1)
    r = reconcile(START, END).accounts[0]
    assert r.opening == (date(2010, 3, 3), 5000)
    assert r.closing == (date(2010, 3, 9), 4000)


def test_accounts_filtered_and_ordered() -> None:
    inactive_quiet = _account(active=False)
    inactive_busy = _account(active=False, name="Busy")
    _txn(inactive_busy, date(2010, 3, 2), -1)
    active = _account(status="expired")
    other = _account()
    result = reconcile(
        START,
        END,
        connection_ids=[
            active.connection_id,
            inactive_quiet.connection_id,
            inactive_busy.connection_id,
        ],
    )
    ids = [r.account_id for r in result.accounts]
    assert ids == [inactive_busy.pk, active.pk]
    assert other.pk not in ids
    assert result.accounts[1].connection_status == "expired"
    assert result.accounts[0].institution == inactive_busy.connection.institution.name
    assert len(reconcile(START, END).accounts) == 3


@override_settings(REPORTING_CURRENCY="EUR")
def test_totals_use_reporting_currency() -> None:
    acc = _account()
    _txn(acc, date(2010, 3, 2), -1000)  # converted to GBP, not EUR
    _txn(acc, date(2010, 3, 3), -500, amount_reporting=-500, reporting_currency="EUR")
    r = reconcile(START, END)
    assert r.overall.currency == "EUR"
    assert r.accounts[0].totals.currency == "EUR"
    assert r.overall.spend == 500
    assert r.overall.unconverted == 1


def test_query_count_is_bounded(django_assert_max_num_queries: Any) -> None:
    accounts = [_account() for _ in range(3)]
    for i, acc in enumerate(accounts):
        _snap(acc, date(2010, 2, 28), 10000)
        _snap(acc, date(2010, 3, 30), 5000)
        for d in range(1, 28):
            _txn(acc, date(2010, 3, d), -(i + 1))
    with django_assert_max_num_queries(6):
        result = reconcile(START, END)
    assert result.overall.spend == 27 * 6
