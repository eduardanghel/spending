"""`selectors.trips`: a trip's cost nets refunds of its purchases, whenever they land.

`selectors.transactions(trip=...)` lists the same rows, so the list adds up to that cost.
"""

from datetime import date, timedelta
from decimal import Decimal
from itertools import count
from typing import Any

import pytest

from connections.models import Account, Connection, Institution
from ledger.models import RefundLink, Transaction, Trip
from ledger.selectors import TripLine, transactions, trips

pytestmark = pytest.mark.django_db

START = date(2026, 9, 1)
END = date(2026, 9, 7)
_seq = count()


def _account() -> Account:
    n = next(_seq)
    inst = Institution.objects.create(
        name=f"Synthetic Bank {n}", country="GB", connector_type="file"
    )
    connection = Connection.objects.create(institution=inst, status="active")
    return Account.objects.create(
        connection=connection, external_id=f"acc_{n}", name="Synthetic", type="card", currency="GBP"
    )


def _trip(name: str = "Japan, Sep 2026", start: date = START, end: date = END) -> Trip:
    return Trip.objects.create(name=name, start=start, end=end, countries=["JP"], source="manual")


def _txn(account: Account, amount: int, day: date, **kw: Any) -> Transaction:
    fields: dict[str, Any] = {
        "account": account,
        "dedupe_hash": f"h-{next(_seq)}",
        "booked_on": day,
        "amount": amount,
        "currency": "GBP",
        "amount_reporting": amount,
        "reporting_currency": "GBP",
        "fx_source": "none",
        "merchant": "Synth Ryokan",
        "country": "JP",
        "flow_kind": "spend" if amount < 0 else "refund",
    }
    fields.update(kw)
    return Transaction.objects.create(**fields)


def _refund(purchase: Transaction, amount: int, day: date, **kw: Any) -> Transaction:
    row = _txn(purchase.account, amount, day, **kw)
    RefundLink.objects.create(refund_txn=row, original_txn=purchase, method="auto")
    return row


def _line(trip: Trip) -> TripLine:
    return next(t for t in trips() if t.id == trip.id)


def test_refund_after_the_trip_ends_nets_its_cost() -> None:
    card, trip = _account(), _trip()
    hotel = _txn(card, -50000, START, trip=trip)
    _txn(card, -2500, END, trip=trip)
    _refund(hotel, 20000, END + timedelta(days=30), country="")
    line = _line(trip)
    assert (line.spend, line.unconverted) == (32500, 0)


def test_partial_refunds_of_one_purchase_both_net() -> None:
    card, trip = _account(), _trip()
    hotel = _txn(card, -50000, START, trip=trip)
    _refund(hotel, 10000, END + timedelta(days=2))
    _refund(hotel, 15000, END + timedelta(days=40))
    assert _line(trip).spend == 25000


def test_manual_link_nets_like_an_auto_one() -> None:
    card, trip = _account(), _trip()
    hotel = _txn(card, -50000, START, trip=trip)
    row = _txn(card, 5000, END + timedelta(days=3), merchant="Synth Ryokan Refunds")
    RefundLink.objects.create(refund_txn=row, original_txn=hotel, method="manual")
    assert _line(trip).spend == 45000


def test_refund_tagged_on_the_same_trip_counts_once() -> None:
    card, trip = _account(), _trip()
    hotel = _txn(card, -50000, START, trip=trip)
    _refund(hotel, 20000, END, trip=trip)
    assert _line(trip).spend == 30000


def test_refund_tagged_on_another_trip_counts_there_only() -> None:
    card, trip = _account(), _trip()
    later = _trip("Japan, Dec 2026", date(2026, 12, 1), date(2026, 12, 5))
    hotel = _txn(card, -50000, START, trip=trip)
    _txn(card, -1000, later.start, trip=later)
    _refund(hotel, 20000, later.start, trip=later)
    assert _line(trip).spend == 50000
    assert _line(later).spend == -19000


def test_refund_of_a_purchase_off_any_trip_changes_no_trip() -> None:
    card, trip = _account(), _trip()
    _txn(card, -50000, START, trip=trip)
    home = _txn(card, -9000, START, country="GB")
    _refund(home, 9000, END + timedelta(days=1))
    assert _line(trip).spend == 50000


def test_unconverted_refund_is_counted_not_zeroed() -> None:
    card, trip = _account(), _trip()
    hotel = _txn(card, -50000, START, trip=trip)
    _refund(
        hotel,
        4000,
        END + timedelta(days=5),
        currency="JPY",
        amount_reporting=None,
        reporting_currency="",
        fx_source="",
    )
    line = _line(trip)
    assert (line.spend, line.unconverted) == (50000, 1)


def test_pending_refund_doesnt_net() -> None:
    card, trip = _account(), _trip()
    hotel = _txn(card, -50000, START, trip=trip)
    _refund(hotel, 4000, END + timedelta(days=5), status="pending")
    assert _line(trip).spend == 50000


def test_converted_foreign_refund_nets_in_reporting_currency() -> None:
    card, trip = _account(), _trip()
    hotel = _txn(
        card,
        -800000,
        START,
        trip=trip,
        currency="JPY",
        amount_reporting=-42000,
        fx_rate=Decimal("0.0525"),
        fx_source="ecb",
    )
    _refund(
        hotel,
        200000,
        END + timedelta(days=5),
        currency="JPY",
        amount_reporting=10400,
        fx_rate=Decimal("0.052"),
        fx_source="ecb",
    )
    assert _line(trip).spend == 31600


# --- the trip's transaction list ------------------------------------------------------------


def _listed(trip: Trip) -> set[int]:
    return set(
        transactions(category=None, account=None, trip=trip.pk, q="").values_list("pk", flat=True)
    )


def test_list_includes_an_untagged_refund_of_a_trip_purchase() -> None:
    card, trip = _account(), _trip()
    hotel = _txn(card, -50000, START, trip=trip)
    refund = _refund(hotel, 20000, END + timedelta(days=30), country="")
    assert _listed(trip) == {hotel.pk, refund.pk}


def test_list_includes_a_manually_linked_refund() -> None:
    card, trip = _account(), _trip()
    hotel = _txn(card, -50000, START, trip=trip)
    row = _txn(card, 5000, END + timedelta(days=3), merchant="Synth Ryokan Refunds")
    RefundLink.objects.create(refund_txn=row, original_txn=hotel, method="manual")
    assert _listed(trip) == {hotel.pk, row.pk}


def test_refund_tagged_on_another_trip_is_listed_there_only() -> None:
    card, trip = _account(), _trip()
    later = _trip("Japan, Dec 2026", date(2026, 12, 1), date(2026, 12, 5))
    hotel = _txn(card, -50000, START, trip=trip)
    dinner = _txn(card, -1000, later.start, trip=later)
    refund = _refund(hotel, 20000, later.start, trip=later)
    assert _listed(trip) == {hotel.pk}
    assert _listed(later) == {dinner.pk, refund.pk}
    rows = transactions(category=None, account=None, trip=later.pk, q="")
    assert rows.count() == 2


def test_refund_tagged_on_the_same_trip_is_listed_once() -> None:
    card, trip = _account(), _trip()
    hotel = _txn(card, -50000, START, trip=trip)
    refund = _refund(hotel, 20000, END, trip=trip)
    rows = transactions(category=None, account=None, trip=trip.pk, q="")
    assert sorted(rows.values_list("pk", flat=True)) == sorted([hotel.pk, refund.pk])


def test_refund_of_a_purchase_off_any_trip_is_not_listed() -> None:
    card, trip = _account(), _trip()
    taxi = _txn(card, -50000, START, trip=trip)
    home = _txn(card, -9000, START, country="GB")
    _refund(home, 9000, END + timedelta(days=1))
    assert _listed(trip) == {taxi.pk}


def test_list_amounts_sum_to_the_trip_spend() -> None:
    card, trip = _account(), _trip()
    later = _trip("Japan, Dec 2026", date(2026, 12, 1), date(2026, 12, 5))
    hotel = _txn(card, -50000, START, trip=trip)
    _txn(card, -2500, END, trip=trip)
    _refund(hotel, 10000, END + timedelta(days=2))
    _refund(hotel, 15000, END + timedelta(days=40), trip=later)
    _txn(card, -1000, later.start, trip=later)
    for t in (trip, later):
        rows = transactions(category=None, account=None, trip=t.pk, q="")
        listed = -sum(r.amount_reporting or 0 for r in rows)
        assert listed == _line(t).spend
    assert _line(trip).spend == 42500
