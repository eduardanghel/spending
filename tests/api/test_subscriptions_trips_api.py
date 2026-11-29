import datetime as dt

import pytest

from connections.models import Account, Connection, Institution
from insights.models import Subscription
from ledger.domain.totals import TotalRow, totals
from ledger.models import Transaction, Trip
from tests.api.conftest import CheckedClient

pytestmark = [pytest.mark.django_db, pytest.mark.urls("tests.urlconfs.api")]


def test_subscription_monthly_equivalent_integer(api_client: CheckedClient) -> None:
    for merchant, interval, amount, rise in [
        ("Zed", 365, 36500, False),
        ("Alpha", 7, 1000, True),
        ("Alpha", 91, 1000, False),
    ]:
        Subscription.objects.create(
            merchant=merchant,
            interval_days=interval,
            typical_amount=amount,
            currency="GBP",
            last_seen=dt.date(2026, 11, 1),
            status="active",
            price_rise_pending=rise,
        )
    body = api_client.get("/api/v1/subscriptions").json()
    assert [(s["merchant"], s["interval_days"]) for s in body] == [
        ("Alpha", 7),
        ("Alpha", 91),
        ("Zed", 365),
    ]
    first = body[0]
    assert set(first) == {
        "id",
        "merchant",
        "interval_days",
        "typical",
        "last_seen",
        "status",
        "price_rise_pending",
        "monthly_equivalent",
    }
    assert first["typical"] == {"amount": 1000, "currency": "GBP"}
    assert first["monthly_equivalent"] == {"amount": 4285, "currency": "GBP"}
    assert first["price_rise_pending"] is True
    assert first["last_seen"] == "2026-11-01"
    assert body[1]["monthly_equivalent"]["amount"] == 329
    assert body[2]["monthly_equivalent"]["amount"] == 3000


def _account() -> Account:
    inst = Institution.objects.create(name="Bank", country="GB", connector_type="file")
    conn = Connection.objects.create(institution=inst, status="active")
    return Account.objects.create(
        connection=conn, external_id="a", name="Main", type="current", currency="GBP"
    )


def test_trip_spend_equals_totals(api_client: CheckedClient) -> None:
    account = _account()
    trip = Trip.objects.create(
        name="Japan", start=dt.date(2026, 9, 1), end=dt.date(2026, 9, 14), countries=["JP"]
    )
    other = Trip.objects.create(name="Spain", start=dt.date(2026, 10, 1), countries=["ES"])
    counter = iter(range(1000))

    def make(
        *,
        amount: int,
        kind: str,
        status: str = "booked",
        reporting: int | None,
        on: Trip | None,
        currency: str = "GBP",
    ) -> None:
        Transaction.objects.create(
            account=account,
            dedupe_hash=f"t{next(counter)}",
            booked_on=dt.date(2026, 9, 5),
            amount=amount,
            currency=currency,
            amount_reporting=reporting,
            reporting_currency="GBP" if reporting is not None else "",
            flow_kind=kind,
            status=status,
            trip=on,
        )

    make(amount=-5000, kind="spend", reporting=-5000, on=trip)
    make(amount=-3000, kind="spend", reporting=-3000, on=trip)
    make(amount=1200, kind="refund", reporting=1200, on=trip)
    make(amount=-9000, kind="transfer", reporting=-9000, on=trip)
    make(amount=-7000, kind="spend", status="pending", reporting=-7000, on=trip)
    make(amount=-80000, kind="spend", reporting=None, on=trip, currency="JPY")
    make(amount=-4000, kind="spend", reporting=-4000, on=other)
    make(amount=-6000, kind="spend", reporting=-6000, on=None)

    expected = totals(
        [
            TotalRow(*row)
            for row in Transaction.objects.filter(trip=trip).values_list(
                "amount_reporting",
                "reporting_currency",
                "amount",
                "flow_kind",
                "status",
                "needs_review",
            )
        ],
        currency="GBP",
    )
    assert expected.spend == 6800
    assert expected.unconverted == 1

    body = api_client.get("/api/v1/trips").json()
    assert [t["name"] for t in body] == ["Spain", "Japan"]
    japan = body[1]
    assert japan == {
        "id": trip.id,
        "name": "Japan",
        "start": "2026-09-01",
        "end": "2026-09-14",
        "countries": ["JP"],
        "spend": {"amount": expected.spend, "currency": "GBP"},
        "unconverted": expected.unconverted,
    }
    assert body[0]["end"] is None
    assert body[0]["spend"] == {"amount": 4000, "currency": "GBP"}
