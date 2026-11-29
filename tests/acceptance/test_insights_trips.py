"""Foreign spend becomes a tagged trip, and re-runs keep it and Eddie's edits, on staging."""

import datetime as dt
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from typing import TYPE_CHECKING

import pytest
from django.db.backends.base.base import BaseDatabaseWrapper

if TYPE_CHECKING:
    from connections.models import Account
    from ledger.models import Transaction

from tests.acceptance.scenario import LOCK_WAIT_SECONDS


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
def sync_lock(db_connection: BaseDatabaseWrapper) -> Iterator[None]:
    """Runs under the sync lock, so a real sync can't change the rows and trips it counts."""
    from ops.locks import job_lock

    with job_lock("sync", wait_seconds=LOCK_WAIT_SECONDS) as got:
        if not got:
            pytest.fail(
                f"another sync held the job lock for {LOCK_WAIT_SECONDS}s; the trips check "
                "can't run alongside it"
            )
        yield


@pytest.fixture
def synthetic(sync_lock: None) -> Iterator[Synthetic]:
    from django.utils import timezone

    from connections.models import Account, Connection, Institution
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
    institution: Institution | None = None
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

        institution = Institution.objects.create(
            name=f"Acceptance Trips {uuid.uuid4().hex[:12]}", country="", connector_type="manual"
        )
        connection = Connection.objects.create(
            institution=institution, status=Connection.Status.ACTIVE
        )
        account = Account.objects.create(
            connection=connection,
            external_id="acceptance-trips",
            name="Synthetic card",
            type="card",
            currency="GBP",
        )

        def make_row(day: dt.date, country: str) -> Transaction:
            return Transaction.objects.create(
                account=account,
                dedupe_hash=uuid.uuid4().hex,
                booked_on=day,
                amount=-1000,
                currency="GBP",
                merchant=f"Acceptance Trip Shop {uuid.uuid4().hex[:12]}",
                country=country,
                status=Transaction.Status.BOOKED,
                flow_kind=FlowKind.SPEND,
            )

        yield Synthetic(
            account=account,
            home=home,
            foreign=foreign,
            foreign_rows=[make_row(day, foreign) for day in foreign_days],
            home_rows=[make_row(day, home) for day in home_days],
            trip_ids=trip_ids,
        )
    finally:
        if institution is not None:
            rows = Transaction.objects.filter(account__connection__institution=institution)
            trip_ids |= set(rows.filter(trip__isnull=False).values_list("trip_id", flat=True))
            rows.delete()
            if trip_ids:
                Trip.objects.filter(id__in=trip_ids).delete()
            Account.objects.filter(connection__institution=institution).delete()
            Connection.objects.filter(institution=institution).delete()
            institution.delete()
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
