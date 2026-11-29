"""The transfers stage (spec S4.6): pairs, re-validation, review reasons, scoping."""

from collections.abc import Callable
from datetime import date
from decimal import Decimal
from itertools import count
from typing import Any

import pytest
from django.test import override_settings

from connections.models import Account, Connection, Institution
from ledger.models import Transaction, TransferPair
from ledger.pipeline import StageContext
from ledger.services.transfers import match_window
from ledger.stages import TransfersStage

pytestmark = pytest.mark.django_db

DAY = date(2026, 11, 10)
_seq = count()
Make = Callable[..., Transaction]


def _account(**kw: Any) -> Account:
    n = next(_seq)
    institution = Institution.objects.create(
        name=f"Synthetic Bank {n}", country="GB", connector_type="banksync"
    )
    connection = Connection.objects.create(institution=institution, status="active")
    fields: dict[str, Any] = {
        "connection": connection,
        "external_id": f"acc_{n}",
        "name": "Synthetic",
        "type": "current",
        "currency": "GBP",
    }
    fields.update(kw)
    return Account.objects.create(**fields)


def _txn(account: Account, amount: int, booked_on: date = DAY, **kw: Any) -> Transaction:
    """A booked, converted row. Same-currency rows carry the reporting amount as is."""
    currency = kw.pop("currency", "GBP")
    reporting = kw.pop("reporting", "GBP")
    fields: dict[str, Any] = {
        "account": account,
        "dedupe_hash": f"h-{next(_seq)}",
        "booked_on": booked_on,
        "amount": amount,
        "currency": currency,
        "reporting_currency": reporting,
    }
    if currency == reporting:
        fields |= {"amount_reporting": amount, "fx_source": "none"}
    else:
        fields |= {"fx_rate": Decimal("1.2"), "fx_source": "ecb"}
    fields.update(kw)
    return Transaction.objects.create(**fields)


def _ctx(**kw: Any) -> StageContext:
    return StageContext(**kw)


def _flags(rows: list[Transaction]) -> list[tuple[Any, ...]]:
    fresh = Transaction.objects.in_bulk([r.id for r in rows])
    return [
        (fresh[r.id].needs_review, fresh[r.id].review_reason, fresh[r.id].updated_at) for r in rows
    ]


@pytest.fixture
def accounts() -> tuple[Account, Account]:
    return _account(), _account()


def test_stage_creates_auto_pairs(accounts: tuple[Account, Account]) -> None:
    a, b = accounts
    out, into = _txn(a, -5000), _txn(b, 5000, date(2026, 11, 11))
    result = TransfersStage().run(_ctx())
    assert result.ok and result.name == "transfers"
    assert result.counts == {
        "pairs_created": 1,
        "pairs_kept": 0,
        "pairs_removed": 0,
        "ambiguous": 0,
    }
    pair = TransferPair.objects.get()
    assert (pair.out_txn_id, pair.in_txn_id, pair.method) == (out.id, into.id, "auto")
    assert pair.confidence == Decimal("0.950")


def test_manual_pair_is_never_touched(accounts: tuple[Account, Account]) -> None:
    a, b = accounts
    # Wildly different amounts: an auto pair would be removed, a manual one stays.
    out, into = _txn(a, -5000), _txn(b, 100)
    TransferPair.objects.create(out_txn=out, in_txn=into, confidence=1, method="manual")
    spare = _txn(b, 5000)  # would pair with `out` if the manual leg were free
    result = match_window(_ctx())
    assert result.counts["pairs_created"] == 0 and result.counts["pairs_removed"] == 0
    assert result.counts["ambiguous"] == 0
    assert TransferPair.objects.get().method == "manual"
    assert not TransferPair.objects.filter(in_txn=spare).exists()


def test_invalid_auto_pair_is_removed(accounts: tuple[Account, Account]) -> None:
    a, b = accounts
    _txn(a, -5000)
    into = _txn(b, 5000)
    match_window(_ctx())
    Transaction.objects.filter(id=into.id).update(
        amount_reporting=None, reporting_currency="", fx_source=""
    )
    result = match_window(_ctx())
    assert result.counts["pairs_removed"] == 1
    assert result.counts["pairs_created"] == 0
    assert not TransferPair.objects.exists()


def test_auto_pair_that_stopped_being_an_edge_is_removed(
    accounts: tuple[Account, Account],
) -> None:
    a, b = accounts
    _txn(a, -5000)
    into = _txn(b, 5000)
    match_window(_ctx())
    Transaction.objects.filter(id=into.id).update(
        booked_on=date(2026, 11, 20)  # now more than 5 days apart
    )
    assert match_window(_ctx()).counts["pairs_removed"] == 1
    assert not TransferPair.objects.exists()


def test_locked_leg_in_auto_pair_removes_it(accounts: tuple[Account, Account]) -> None:
    a, b = accounts
    out = _txn(a, -5000)
    _txn(b, 5000)
    match_window(_ctx())
    Transaction.objects.filter(id=out.id).update(flow_kind_locked=True)
    result = match_window(_ctx())
    assert result.counts["pairs_removed"] == 1 and result.counts["pairs_created"] == 0


def test_rerun_is_idempotent(accounts: tuple[Account, Account]) -> None:
    a, b = accounts
    _txn(a, -5000)
    _txn(b, 5000)
    _txn(a, -700, date(2026, 11, 1))
    _txn(b, 700, date(2026, 11, 1))
    cluster_c = _account()
    cluster = [
        _txn(a, -300, date(2026, 10, 1)),
        _txn(b, 300, date(2026, 10, 1)),
        _txn(cluster_c, 300, date(2026, 10, 1)),
    ]
    first = match_window(_ctx())
    flags = _flags(cluster)
    snapshot = list(TransferPair.objects.order_by("id").values_list("id", "out_txn", "in_txn"))
    second = match_window(_ctx())
    assert first.counts["pairs_created"] == 2
    assert second.counts == {
        "pairs_created": 0,
        "pairs_kept": 2,
        "pairs_removed": 0,
        "ambiguous": 3,
    }
    assert flags == _flags(cluster)
    assert all(f[:2] == (True, "transfer_ambiguous") for f in flags)
    assert snapshot == list(
        TransferPair.objects.order_by("id").values_list("id", "out_txn", "in_txn")
    )


def test_ambiguous_reason_set_and_cleared(accounts: tuple[Account, Account]) -> None:
    a, b = accounts
    c = _account()
    out = _txn(a, -5000)
    in_b = _txn(b, 5000)
    in_c = _txn(c, 5000)  # two equally good inflows: ambiguous
    result = match_window(_ctx())
    assert result.counts["pairs_created"] == 0 and result.counts["ambiguous"] == 3
    for row in (out, in_b, in_c):
        row.refresh_from_db()
        assert (row.needs_review, row.review_reason) == (True, "transfer_ambiguous")
    # One candidate disappears: the rest pair and the flags go.
    Transaction.objects.filter(id=in_c.id).update(status="pending")
    result = match_window(_ctx())
    assert result.counts["pairs_created"] == 1 and result.counts["ambiguous"] == 0
    for row in (out, in_b):
        row.refresh_from_db()
        assert (row.needs_review, row.review_reason) == (False, "")


def test_ambiguous_overwrites_unmatched_but_other_flags_survive(
    accounts: tuple[Account, Account],
) -> None:
    a, b = accounts
    c = _account()
    out = _txn(a, -5000, needs_review=True, review_reason="transfer_unmatched")
    _txn(b, 5000)
    _txn(c, 5000)
    match_window(_ctx())
    out.refresh_from_db()
    assert out.review_reason == "transfer_ambiguous"
    # A row flagged by someone else is never cleared by this stage.
    other = _txn(a, -123, needs_review=True, review_reason="transfer_unmatched")
    match_window(_ctx())
    other.refresh_from_db()
    assert (other.needs_review, other.review_reason) == (True, "transfer_unmatched")


def test_pending_and_unconverted_legs_ignored(accounts: tuple[Account, Account]) -> None:
    a, b = accounts
    _txn(a, -5000, status="pending")
    _txn(b, 5000)
    unconverted = Transaction.objects.create(
        account=a, dedupe_hash="u", booked_on=DAY, amount=-5000, currency="GBP"
    )
    result = match_window(_ctx())
    assert result.counts["pairs_created"] == 0 and result.counts["ambiguous"] == 0
    assert not TransferPair.objects.exists()
    unconverted.refresh_from_db()
    assert not unconverted.needs_review


def test_inactive_account_ignored() -> None:
    a, b = _account(), _account(is_active=False)
    rows = [_txn(a, -5000), _txn(b, 5000)]
    counts = match_window(_ctx()).counts
    assert counts["pairs_created"] == 0 and counts["ambiguous"] == 0
    assert [f[:2] for f in _flags(rows)] == [(False, ""), (False, "")]


def test_locked_and_zero_legs_ignored(accounts: tuple[Account, Account]) -> None:
    a, b = accounts
    _txn(a, -5000, flow_kind_locked=True)
    _txn(b, 5000)
    _txn(a, 0)
    assert match_window(_ctx()).counts["pairs_created"] == 0


def test_window_limits_what_is_matched(accounts: tuple[Account, Account]) -> None:
    a, b = accounts
    _txn(a, -5000, date(2026, 1, 10))
    _txn(b, 5000, date(2026, 1, 10))
    far = _ctx(since=date(2026, 11, 1), until=date(2026, 11, 30))
    assert match_window(far).counts["pairs_created"] == 0
    # Seen through the padding only: an earlier run's call, so nothing is written.
    padded = _ctx(since=date(2026, 1, 14), until=date(2026, 1, 20))
    assert match_window(padded).counts["pairs_created"] == 0
    inside = _ctx(since=date(2026, 1, 10), until=date(2026, 1, 20))
    assert match_window(inside).counts["pairs_created"] == 1


@override_settings(REPORTING_CURRENCY="EUR")
def test_leg_converted_into_old_reporting_currency_is_ignored(
    accounts: tuple[Account, Account],
) -> None:
    a, b = accounts
    _txn(a, -5000)  # reporting_currency GBP, but the setting is now EUR
    _txn(b, 5000)
    result = match_window(_ctx())
    assert result.counts["pairs_created"] == 0 and result.counts["ambiguous"] == 0
    assert not TransferPair.objects.exists()


@override_settings(REPORTING_CURRENCY="EUR")
def test_legs_converted_into_eur_pair(accounts: tuple[Account, Account]) -> None:
    a, b = accounts
    out = _txn(a, -5000, currency="EUR", reporting="EUR")
    # 4300 GBP at 1.16 is 4988 EUR: within 2% of 5000
    into = _txn(b, 4300, currency="GBP", reporting="EUR", amount_reporting=4988)
    assert match_window(_ctx()).counts["pairs_created"] == 1
    pair = TransferPair.objects.get()
    assert (pair.out_txn_id, pair.in_txn_id) == (out.id, into.id)


def test_stage_only_touches_given_connections() -> None:
    a, b, c, d = _account(), _account(), _account(), _account()
    _txn(a, -5000)
    _txn(b, 5000)
    out2, in2 = _txn(c, -900), _txn(d, 900)
    result = match_window(_ctx(connection_ids=(a.connection_id, b.connection_id)))
    assert result.counts["pairs_created"] == 1
    assert not TransferPair.objects.filter(out_txn=out2).exists()
    # An auto pair that is invalid but half outside the run's connections stays put.
    TransferPair.objects.create(out_txn=out2, in_txn=in2, confidence=Decimal("0.9"), method="auto")
    Transaction.objects.filter(id=in2.id).update(
        amount_reporting=None, reporting_currency="", fx_source=""
    )
    result = match_window(_ctx(connection_ids=(a.connection_id, b.connection_id)))
    assert result.counts["pairs_removed"] == 0
    assert TransferPair.objects.filter(out_txn=out2).exists()
    # Once both legs are in scope, the invalid pair goes.
    assert (
        match_window(_ctx(connection_ids=(c.connection_id, d.connection_id))).counts[
            "pairs_removed"
        ]
        == 1
    )


def _ambiguous_cluster(booked_on: date) -> list[Transaction]:
    a, b, c = _account(), _account(), _account()
    return [_txn(a, -5000, booked_on), _txn(b, 5000, booked_on), _txn(c, 5000, booked_on)]


def _flag(rows: list[Transaction]) -> None:
    Transaction.objects.filter(id__in=[r.id for r in rows]).update(
        needs_review=True, review_reason="transfer_ambiguous"
    )


def test_flag_outside_connection_scope_is_kept() -> None:
    cluster = _ambiguous_cluster(DAY)
    _flag(cluster)
    other = _account()
    match_window(_ctx(connection_ids=(other.connection_id,)))
    assert all(f[:2] == (True, "transfer_ambiguous") for f in _flags(cluster))


def test_flag_outside_date_window_is_kept() -> None:
    cluster = _ambiguous_cluster(date(2026, 1, 10))
    _flag(cluster)
    match_window(_ctx(since=date(2026, 11, 1), until=date(2026, 11, 30)))
    assert all(f[:2] == (True, "transfer_ambiguous") for f in _flags(cluster))


def test_window_edge_sees_the_whole_picture_before_pairing() -> None:
    a, b, c = _account(), _account(), _account()
    out = _txn(a, -5000, date(2026, 11, 11))
    far = _txn(b, 5000, date(2026, 11, 7))
    near = _txn(c, 5000, date(2026, 11, 15))
    result = match_window(_ctx(since=date(2026, 11, 15)))
    assert not TransferPair.objects.exists()
    assert result.counts["pairs_created"] == 0
    # Only the leg inside the window is flagged; the others belong to an earlier run.
    assert [f[:2] for f in _flags([out, far, near])] == [
        (False, ""),
        (False, ""),
        (True, "transfer_ambiguous"),
    ]
    assert result.counts["ambiguous"] == 1


def test_window_run_does_not_unflag_legs_it_cannot_judge() -> None:
    a, b, c = _account(), _account(), _account()
    out = _txn(a, -5000, date(2026, 11, 11))
    ins = [_txn(b, 5000, date(2026, 11, 6)), _txn(c, 5000, date(2026, 11, 6))]
    match_window(_ctx())
    assert all(f[:2] == (True, "transfer_ambiguous") for f in _flags([out, *ins]))
    match_window(_ctx(since=date(2026, 11, 15)))
    assert all(f[:2] == (True, "transfer_ambiguous") for f in _flags([out, *ins]))


def test_padding_pair_outside_the_window_is_not_created() -> None:
    a, b = _account(), _account()
    _txn(a, -5000, date(2026, 11, 11))
    _txn(b, 5000, date(2026, 11, 12))
    result = match_window(_ctx(since=date(2026, 11, 15), until=date(2026, 11, 20)))
    assert result.counts["pairs_created"] == 0
    assert not TransferPair.objects.exists()
    # A run whose window holds one of the legs does pair them.
    assert match_window(_ctx(since=date(2026, 11, 12))).counts["pairs_created"] == 1


# (account index, reporting-currency amount, day offset, foreign leg?)
_Leg = tuple[int, int, int, bool]
_MATCHING_CASES: dict[str, tuple[list[_Leg], int, int]] = {
    "same_currency_exact": ([(0, -10000, 0, False), (1, 10000, 0, False)], 1, 0),
    "same_currency_off_by_one": ([(0, -10000, 0, False), (1, 9999, 0, False)], 0, 0),
    "cross_currency_inside_band": ([(0, -50000, 0, False), (1, 49001, 0, True)], 1, 0),
    "cross_currency_outside_band": ([(0, -50000, 0, False), (1, 48999, 0, True)], 0, 0),
    "six_day_gap": ([(0, -10000, 0, False), (1, 10000, 6, False)], 0, 0),
    "inflow_before_outflow": ([(0, -10000, 2, False), (1, 10000, 0, False)], 1, 0),
    "rival_inflows": (
        [(0, -10000, 0, False), (1, 10000, 0, False), (2, 10000, 0, False)],
        0,
        3,
    ),
    "interchangeable_legs": (
        [(0, -10000, 0, False), (0, -10000, 0, False), (1, 10000, 0, False), (1, 10000, 0, False)],
        2,
        0,
    ),
}


@pytest.mark.parametrize("case", list(_MATCHING_CASES))
@pytest.mark.parametrize("reporting", ["GBP", "EUR"])
def test_matching_rules_hold_in_any_reporting_currency(reporting: str, case: str) -> None:
    legs, pairs, ambiguous = _MATCHING_CASES[case]
    with override_settings(REPORTING_CURRENCY=reporting):
        accts = [_account(currency=reporting) for _ in range(3)]
        for idx, amount, offset, foreign in legs:
            booked = date(2026, 11, 10 + offset)
            if foreign:
                _txn(
                    accts[idx],
                    amount * 6 // 5,
                    booked,
                    currency="USD",
                    reporting=reporting,
                    amount_reporting=amount,
                )
            else:
                _txn(accts[idx], amount, booked, currency=reporting, reporting=reporting)
        counts = match_window(_ctx()).counts
    assert (counts["pairs_created"], counts["ambiguous"]) == (pairs, ambiguous)
