"""Foreign spend becomes a tagged trip, and re-runs keep it and Eddie's edits, on staging."""

import datetime as dt
from collections.abc import Iterator
from dataclasses import dataclass
from typing import TYPE_CHECKING

import pytest

from spending.money import minor_exponent
from tests.acceptance.conftest import Fetch
from tests.acceptance.insights_data import add_raw_transaction, new_tag, synthetic_account

if TYPE_CHECKING:
    from connections.models import Account
    from ledger.models import Transaction


@dataclass
class Synthetic:
    """A throwaway account with three foreign days then two home days, oldest first."""

    account: "Account"
    home: str
    foreign: str
    foreign_rows: list["Transaction"]
    home_rows: list["Transaction"]
    trip_ids: set[int]

    @property
    def all_ids(self) -> list[int]:
        return [r.id for r in self.foreign_rows + self.home_rows]


@pytest.fixture
def synthetic(sync_lock: None) -> Iterator[Synthetic]:
    from django.utils import timezone

    from ledger.models import FlowKind, Residence, Transaction, Trip

    today = timezone.localdate()
    foreign_days = [today - dt.timedelta(days=n) for n in (20, 19, 18)]
    home_days = [today - dt.timedelta(days=n) for n in (17, 16)]

    def home_on(day: dt.date) -> str | None:
        found = Residence.objects.filter(since__lte=day).order_by("-since").first()
        return found.country if found else None

    created_residence: Residence | None = None
    if not Residence.objects.exists():
        created_residence = Residence.objects.create(country="GB", since=dt.date(2000, 1, 1))
    trip_ids: set[int] = set()
    try:
        homes = {home_on(day) for day in foreign_days + home_days}
        if len(homes) != 1 or None in homes:
            pytest.fail(
                f"the staging Residence rows give {sorted(map(str, homes))} as the home over "
                f"{foreign_days[0]} to {home_days[-1]}; the test needs one home on all five "
                "days and won't guess"
            )
        home = homes.pop()
        assert home is not None
        foreign = "FR" if home == "JP" else "JP"

        with synthetic_account("Trips", kind="card", currency="GBP") as account:

            def make_row(day: dt.date, country: str) -> Transaction:
                return add_raw_transaction(
                    account,
                    amount=-1000,
                    day=day,
                    merchant=f"Acceptance Trip Shop {new_tag()}",
                    currency="GBP",
                    country=country,
                    status=Transaction.Status.BOOKED,
                    flow_kind=FlowKind.SPEND,
                )

            try:
                yield Synthetic(
                    account=account,
                    home=home,
                    foreign=foreign,
                    foreign_rows=[make_row(day, foreign) for day in foreign_days],
                    home_rows=[make_row(day, home) for day in home_days],
                    trip_ids=trip_ids,
                )
            finally:
                # The account's cleanup deletes the rows; the trips they were on go after.
                trip_ids |= set(
                    Transaction.objects.filter(account=account, trip__isnull=False).values_list(
                        "trip_id", flat=True
                    )
                )
    finally:
        if trip_ids:
            Trip.objects.filter(id__in=trip_ids).delete()
        if created_residence is not None:
            created_residence.delete()


def test_trip_tagged_on_staging(synthetic: Synthetic) -> None:
    from ledger.domain.trips import trip_name
    from ledger.models import Transaction, Trip
    from ledger.pipeline import StageContext
    from ledger.stages import TripsStage

    foreign = synthetic.foreign
    foreign_rows, home_rows = synthetic.foreign_rows, synthetic.home_rows
    all_ids = synthetic.all_ids
    foreign_days = [r.booked_on for r in foreign_rows]

    ctx = StageContext(connection_ids=(synthetic.account.connection_id,))
    result = TripsStage().run(ctx)
    trip_ids = synthetic.trip_ids
    trip_ids |= set(
        Transaction.objects.filter(id__in=all_ids, trip__isnull=False).values_list(
            "trip_id", flat=True
        )
    )
    assert result.ok, "the trips stage failed"
    assert result.counts["trips_created"] == 1, result.counts
    assert result.counts["rows_tagged"] == 3, result.counts
    assert result.counts["no_residence"] == 0, result.counts

    assert len(trip_ids) == 1, f"expected one trip holding the test rows, found {trip_ids}"
    trip = Trip.objects.get(id=trip_ids.copy().pop())
    assert trip.source == Trip.Source.AUTO
    assert trip.name == trip_name(foreign, foreign_days[0])
    assert trip.start == foreign_days[0]
    assert trip.end == foreign_days[-1]
    assert trip.countries == [foreign]
    tagged = set(Transaction.objects.filter(trip=trip).values_list("id", flat=True))
    assert tagged == {r.id for r in foreign_rows}, "the trip holds the wrong rows"
    assert not Transaction.objects.filter(
        id__in=[r.id for r in home_rows], trip__isnull=False
    ).exists(), "a home row was tagged"

    stamps = dict(Transaction.objects.filter(id__in=all_ids).values_list("id", "updated_at"))
    before = (trip.name, trip.auto_name, trip.start, trip.end, trip.countries, trip.source)
    again = TripsStage().run(ctx)
    assert again.ok, "the second trips run failed"
    for key in (
        "trips_created",
        "trips_updated",
        "trips_removed",
        "rows_tagged",
        "rows_untagged",
    ):
        assert again.counts[key] == 0, f"the second run changed {key}: {again.counts}"
    trip.refresh_from_db()
    after = (trip.name, trip.auto_name, trip.start, trip.end, trip.countries, trip.source)
    assert after == before, "the second run changed the trip"
    assert dict(Transaction.objects.filter(id__in=all_ids).values_list("id", "updated_at")) == (
        stamps
    ), "the second run touched a row"


def test_admin_move_survives_a_rerun_on_staging(synthetic: Synthetic) -> None:
    from django.contrib.admin.sites import site
    from django.contrib.auth import get_user_model
    from django.forms.models import model_to_dict
    from django.test import RequestFactory

    from ledger.admin import TransactionAdmin
    from ledger.models import Transaction, Trip
    from ledger.pipeline import StageContext
    from ledger.stages import TripsStage

    ctx = StageContext(connection_ids=(synthetic.account.connection_id,))
    assert TripsStage().run(ctx).ok, "the trips stage failed"
    ids = [r.id for r in synthetic.foreign_rows]
    found = set(
        Transaction.objects.filter(id__in=ids, trip__isnull=False).values_list("trip_id", flat=True)
    )
    synthetic.trip_ids |= found
    assert len(found) == 1, f"expected one trip holding the foreign rows, found {found}"
    trip_id = found.pop()

    # Eddie takes the middle row off the trip in the admin change form.
    moved = Transaction.objects.get(id=ids[1])
    request = RequestFactory().post("/")
    request.user = get_user_model()(username="acceptance", is_staff=True, is_superuser=True)
    admin = TransactionAdmin(Transaction, site)
    form_class = admin.get_form(request, moved, change=True)
    initial = model_to_dict(moved, fields=form_class.base_fields)
    data = {k: ("" if v is None else v) for k, v in initial.items() if v is not False}
    data["trip"] = ""
    form = form_class(data, instance=moved)
    assert form.is_valid(), form.errors.as_json()
    admin.save_model(request, form.save(commit=False), form, change=True)
    moved.refresh_from_db()
    assert (moved.trip_id, moved.trip_locked) == (None, True), "the admin save didn't lock"

    again = TripsStage().run(ctx)
    assert again.ok, "the second trips run failed"
    moved.refresh_from_db()
    assert moved.trip_id is None, "the re-run put the row back on a trip"
    assert moved.trip_locked
    rest = set(
        Transaction.objects.filter(id__in=[ids[0], ids[2]]).values_list("trip_id", flat=True)
    )
    assert rest == {trip_id}, f"the other rows moved: {rest}"
    trip = Trip.objects.get(id=trip_id)
    assert trip.source == Trip.Source.AUTO, "the trip turned manual"
    assert again.counts["trips_created"] == 0, again.counts


def test_admin_rename_after_a_sync_keeps_the_sync_on_staging(synthetic: Synthetic) -> None:
    from django.contrib.admin.sites import site
    from django.contrib.auth import get_user_model
    from django.test import RequestFactory

    from ledger.admin import TripAdmin
    from ledger.models import Transaction, Trip
    from ledger.pipeline import StageContext
    from ledger.stages import TripsStage

    ctx = StageContext(connection_ids=(synthetic.account.connection_id,))
    assert TripsStage().run(ctx).ok, "the trips stage failed"
    rows = synthetic.foreign_rows
    found = set(
        Transaction.objects.filter(id__in=[r.id for r in rows], trip__isnull=False).values_list(
            "trip_id", flat=True
        )
    )
    synthetic.trip_ids |= found
    assert len(found) == 1, f"expected one trip holding the foreign rows, found {found}"
    trip = Trip.objects.get(id=found.pop())

    # Eddie opens the trip's change form. It posts back what it shows, as a browser would.
    request = RequestFactory().post("/")
    request.user = get_user_model()(username="acceptance", is_staff=True, is_superuser=True)
    admin = TripAdmin(Trip, site)
    form_class = admin.get_form(request, trip, change=True)
    shown: dict[str, str] = {}
    for field in form_class(instance=trip):
        value = field.value()
        shown[field.html_name] = shown[field.html_initial_name] = (
            "" if value is None else str(value)
        )

    # A sync lands while the form is open: the first foreign day turns out to be home spend.
    Transaction.objects.filter(id=rows[0].id).update(country=synthetic.home)
    assert TripsStage().run(ctx).ok, "the trips stage failed after the first day went home"
    trip.refresh_from_db()
    assert trip.start == rows[1].booked_on, "the sync didn't move the trip's start"
    synced = (trip.start, trip.end, trip.countries, trip.source)

    form = form_class({**shown, "name": "Acceptance rename"}, instance=trip)
    assert form.is_valid(), form.errors.as_json()
    admin.save_model(request, form.save(commit=False), form, change=True)
    trip.refresh_from_db()
    # Checked before the next sync, which would put stale dates right again by itself.
    assert (trip.start, trip.end, trip.countries, trip.source) == synced, (
        "the rename wrote the form's stale fields back"
    )

    again = TripsStage().run(ctx)
    assert again.ok, "the trips stage failed after the rename"
    trip.refresh_from_db()
    assert (trip.name, trip.name_edited) == ("Acceptance rename", True)
    assert (trip.start, trip.end) == (rows[1].booked_on, rows[2].booked_on)
    assert trip.countries == [synthetic.foreign]
    assert trip.source == Trip.Source.AUTO


def test_trip_cost_nets_a_refund_after_the_trip_on_staging(
    sync_lock: None, fetch: Fetch, api_token: str
) -> None:
    """A trip purchase refunded after the trip ends: `GET /trips` shows the net cost, and
    the trip's transaction list holds the refund, so the list adds up to that cost."""
    from django.conf import settings
    from django.utils import timezone

    from ledger.models import RefundLink
    from ledger.pipeline import StageContext
    from ledger.stages import RefundsStage
    from tests.acceptance.insights_data import (
        add_transaction,
        new_tag,
        synthetic_account,
        synthetic_trip,
    )

    today = timezone.localdate()
    start, end = today - dt.timedelta(days=20), today - dt.timedelta(days=18)
    merchant = f"Acceptance Ryokan {new_tag()}"
    with (
        synthetic_account("Trip Refunds", kind="card") as card,
        synthetic_trip(start=start, end=end, countries=["JP"]) as trip,
    ):
        hotel = add_transaction(card, amount=-5000, day=start, merchant=merchant, trip=trip)
        cafe = f"Acceptance Cafe {new_tag()}"
        add_transaction(card, amount=-1200, day=end, merchant=cafe, trip=trip)
        credit = add_transaction(card, amount=2000, day=today, merchant=merchant)
        result = RefundsStage().run(StageContext(connection_ids=(card.connection_id,)))
        assert result.ok, "the refunds stage failed"
        assert RefundLink.objects.filter(refund_txn=credit, original_txn=hotel).exists(), (
            "the refund was not linked to the trip purchase"
        )

        path = "/api/v1/trips"
        resp = fetch(path, headers={"Authorization": f"Bearer {api_token}"})
        assert resp.status == 200, f"{path} got {resp.status}"
        line = next((t for t in resp.body if t["id"] == trip.id), None)
        assert line is not None, "the trip is missing from /trips"
        assert line["spend"] == {
            "amount": 4200,
            "currency": settings.REPORTING_CURRENCY,
            "exponent": minor_exponent(settings.REPORTING_CURRENCY),
        }, "the trip's cost did not net the refund of its purchase"
        assert line["unconverted"] == 0

        path = f"/api/v1/transactions?trip={trip.id}&limit=100"
        resp = fetch(path, headers={"Authorization": f"Bearer {api_token}"})
        assert resp.status == 200, f"{path} got {resp.status}"
        assert resp.body["next"] is None, "the trip's list spilled onto a second page"
        rows = resp.body["results"]
        assert credit.id in {r["id"] for r in rows}, "the trip's list left out the refund"
        assert len(rows) == 3, f"expected the two purchases and the refund, got {len(rows)}"
        listed = -sum(r["amount_reporting"]["amount"] for r in rows)
        assert listed == line["spend"]["amount"], (
            f"the trip's list sums to {listed}, but the trip's spend is {line['spend']['amount']}"
        )
