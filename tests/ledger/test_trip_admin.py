"""A trip form opened before a sync and saved after it keeps what the sync wrote (spec S4.7)."""

from datetime import date, timedelta
from html.parser import HTMLParser
from typing import Any

import pytest
from django.contrib.auth import get_user_model
from django.test import Client

from connections.models import Account, Connection, Institution
from ledger.models import Residence, Transaction, Trip
from ledger.pipeline import StageContext
from ledger.services.trips import tag_trips

pytestmark = pytest.mark.django_db

TODAY = date(2026, 11, 20)
SEP = date(2026, 9, 1)


class _FormFields(HTMLParser):
    """The values a browser would post for the change form, hidden inputs included."""

    def __init__(self) -> None:
        super().__init__()
        self.data: dict[str, str] = {}
        self._select: str | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = dict(attrs)
        name = a.get("name")
        if tag == "input" and name and a.get("type") not in ("submit", "checkbox"):
            self.data[name] = a.get("value") or ""
        elif tag == "select" and name:
            self._select = name
        elif tag == "option" and self._select and "selected" in a:
            self.data[self._select] = a.get("value") or ""
        elif tag == "textarea" and name:
            self.data[name] = ""

    def handle_endtag(self, tag: str) -> None:
        if tag == "select":
            self._select = None


@pytest.fixture
def staff(client: Client) -> Client:
    user = get_user_model().objects.create_superuser("staff", "staff@example.com", "pw")
    client.force_login(user)
    return client


def _url(trip: Trip) -> str:
    return f"/admin/ledger/trip/{trip.id}/change/"


def _open(client: Client, trip: Trip) -> dict[str, str]:
    """Open the change form and return what it would post untouched."""
    response = client.get(_url(trip))
    assert response.status_code == 200
    parser = _FormFields()
    parser.feed(response.content.decode())
    return {k: v for k, v in parser.data.items() if k != "csrfmiddlewaretoken"}


def _japan() -> list[Transaction]:
    Residence.objects.create(country="GB", since=date(2000, 1, 1))
    institution = Institution.objects.create(
        name="Synthetic Bank", country="GB", connector_type="banksync"
    )
    conn = Connection.objects.create(institution=institution, status="active")
    account = Account.objects.create(
        connection=conn, external_id="acc_1", name="Synthetic", type="current", currency="GBP"
    )
    return [
        Transaction.objects.create(
            account=account,
            dedupe_hash=f"h-trip-admin-{i}",
            booked_on=SEP + timedelta(days=i),
            amount=-1000,
            currency="GBP",
            country="JP" if i < 3 else "GB",
            flow_kind="spend",
            status="booked",
        )
        for i in range(5)
    ]


def _sync() -> None:
    assert tag_trips(StageContext(), today=TODAY).ok


def test_rename_after_a_sync_moved_the_trip_keeps_the_sync(staff: Client) -> None:
    jp = _japan()
    _sync()
    trip = Trip.objects.get()
    form = _open(staff, trip)
    # A sync lands while the form is open: the first day turns out to be home spend.
    Transaction.objects.filter(id=jp[0].id).update(country="GB")
    _sync()
    trip.refresh_from_db()
    synced = (trip.start, trip.end, trip.countries, trip.source)
    assert synced == (SEP + timedelta(days=1), SEP + timedelta(days=2), ["JP"], "auto")

    response = staff.post(_url(trip), {**form, "name": "Tokyo"})
    assert response.status_code == 302
    trip.refresh_from_db()
    assert (trip.name, trip.name_edited) == ("Tokyo", True)
    assert (trip.start, trip.end, trip.countries, trip.source) == synced


def test_untouched_save_writes_nothing_back(staff: Client) -> None:
    jp = _japan()
    _sync()
    trip = Trip.objects.get()
    form = _open(staff, trip)
    Transaction.objects.filter(id=jp[0].id).update(country="GB")
    _sync()
    trip.refresh_from_db()
    before = (trip.name, trip.start, trip.end, trip.countries, trip.source, trip.name_edited)
    assert staff.post(_url(trip), form).status_code == 302
    trip.refresh_from_db()
    after = (trip.name, trip.start, trip.end, trip.countries, trip.source, trip.name_edited)
    assert after == before


def test_a_field_eddie_changed_is_still_saved(staff: Client) -> None:
    _japan()
    _sync()
    trip = Trip.objects.get()
    form = _open(staff, trip)
    response = staff.post(_url(trip), {**form, "source": "manual", "end": "2026-09-05"})
    assert response.status_code == 302
    trip.refresh_from_db()
    assert (trip.source, trip.end, trip.name_edited) == ("manual", date(2026, 9, 5), False)
    assert trip.start == SEP


def test_saving_a_trip_the_sync_deleted_does_not_bring_it_back(staff: Client) -> None:
    jp = _japan()
    _sync()
    trip = Trip.objects.get()
    form = _open(staff, trip)
    # The foreign days were home spend after all, so the sync removes the trip.
    Transaction.objects.filter(id__in=[r.id for r in jp]).update(country="GB")
    _sync()
    assert not Trip.objects.exists()

    response = staff.post(_url(trip), {**form, "name": "Tokyo"}, follow=True)
    assert response.status_code == 200
    assert not Trip.objects.exists()


def test_a_delete_landing_between_load_and_save_is_refused(
    staff: Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ledger.admin import TripAdmin

    _japan()
    _sync()
    trip = Trip.objects.get()
    form = _open(staff, trip)
    real = TripAdmin.save_form

    def delete_then_save(self: TripAdmin, *args: Any, **kwargs: Any) -> Any:
        # The stage deletes the trip after the view loaded it, before the save.
        Trip.objects.filter(id=trip.id).delete()
        return real(self, *args, **kwargs)

    monkeypatch.setattr(TripAdmin, "save_form", delete_then_save)
    response = staff.post(_url(trip), {**form, "name": "Tokyo"}, follow=True)
    assert response.status_code == 200
    # The stage deletes from its own connection. Here the delete shares the refused save's
    # transaction and rolls back with it, so what's checked is that no rename was written.
    assert not Trip.objects.filter(name="Tokyo").exists()
    messages = [str(m) for m in response.context["messages"]]
    assert any("no longer exists" in m for m in messages), messages


def test_a_change_that_no_longer_fits_the_sync_is_refused(staff: Client) -> None:
    jp = _japan()
    _sync()
    trip = Trip.objects.get()
    form = _open(staff, trip)
    Transaction.objects.filter(id=jp[0].id).update(country="GB")
    _sync()  # the trip now starts a day later
    # An end on the old first day was fine in the form, but ends before the synced start.
    response = staff.post(_url(trip), {**form, "end": SEP.isoformat()}, follow=True)
    assert response.status_code == 200
    trip.refresh_from_db()
    assert (trip.start, trip.end) == (SEP + timedelta(days=1), SEP + timedelta(days=2))
    messages = [str(m) for m in response.context["messages"]]
    assert any("Nothing was saved" in m for m in messages), messages
