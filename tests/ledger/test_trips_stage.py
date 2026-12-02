"""The trips stage (spec S4.7): residence, detection, naming, and keeping Eddie's edits."""

import contextlib
import re
from datetime import date, timedelta
from typing import Any

import pytest
from django.core.exceptions import ValidationError
from django.db import IntegrityError, connection, transaction
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from connections.models import Account
from ledger.models import Residence, Transaction, Trip
from ledger.pipeline import StageContext
from ledger.services.trips import tag_trips
from ledger.stages import TripsStage
from tests.factories import (
    AccountFactory,
    ResidenceFactory,
    TransactionFactory,
    TripFactory,
    UserFactory,
)
from tests.rowlocks import DEBITS_FIRST_LOCK, row_locks, rows_locked_by

pytestmark = pytest.mark.django_db

TODAY = date(2026, 11, 20)
SEP = date(2026, 9, 1)

ZERO = {
    "trips_created": 0,
    "trips_updated": 0,
    "trips_removed": 0,
    "rows_tagged": 0,
    "rows_untagged": 0,
    "no_residence": 0,
}


def _account() -> Account:
    return AccountFactory.create()


def _txn(account: Account, booked_on: date, country: str = "", **kw: Any) -> Transaction:
    fields: dict[str, Any] = {
        "booked_on": booked_on,
        "amount": -1000,
        "country": country,
        "flow_kind": "spend",
    }
    fields.update(kw)
    return TransactionFactory.create(account=account, **fields)


def _home(country: str = "GB", since: date = date(2000, 1, 1)) -> Residence:
    return ResidenceFactory.create(country=country, since=since)


def _japan(account: Account, start: date = SEP) -> list[Transaction]:
    """Three JP days from `start`, then two GB days: a closed three-day trip."""
    rows = [_txn(account, start + timedelta(days=i), "JP") for i in range(3)]
    for i in (3, 4):
        _txn(account, start + timedelta(days=i), "GB")
    return rows


def _run(**kw: Any) -> dict[str, int]:
    result = tag_trips(StageContext(**kw), today=TODAY)
    assert result.name == "trips"
    assert result.ok
    return dict(result.counts)


def _trip_of(row: Transaction) -> int | None:
    return Transaction.objects.get(id=row.id).trip_id


def test_creates_named_trip_and_tags_rows() -> None:
    _home()
    a = _account()
    jp = _japan(a)
    blank = _txn(a, SEP + timedelta(days=1))
    counts = _run()
    assert counts == {**ZERO, "trips_created": 1, "rows_tagged": 4}
    trip = Trip.objects.get()
    assert (trip.name, trip.auto_name) == ("Japan, Sep 2026", "Japan, Sep 2026")
    assert (trip.start, trip.end, trip.countries) == (SEP, SEP + timedelta(days=2), ["JP"])
    assert (trip.source, trip.name_edited) == ("auto", False)
    assert {r.id for r in trip.transactions.all()} == {r.id for r in [*jp, blank]}


def test_home_country_rows_not_tagged() -> None:
    _home()
    a = _account()
    _japan(a)
    home_row = _txn(a, SEP + timedelta(days=1), "GB")
    _run()
    assert Trip.objects.count() == 1
    assert _trip_of(home_row) is None


def test_rerun_idempotent() -> None:
    _home()
    a = _account()
    _japan(a)
    _txn(a, SEP + timedelta(days=1))
    _run()
    stamps = dict(Transaction.objects.values_list("id", "updated_at"))
    trip_before = Trip.objects.values().get()
    assert _run() == ZERO
    assert dict(Transaction.objects.values_list("id", "updated_at")) == stamps
    assert Trip.objects.values().get() == trip_before


def test_edited_name_survives() -> None:
    _home()
    a = _account()
    _japan(a)
    _run()
    Trip.objects.update(name="Tokyo with friends", name_edited=True)
    # One more foreign day before the trip moves its start into August.
    early = _txn(a, SEP - timedelta(days=1), "JP")
    counts = _run()
    assert counts == {**ZERO, "trips_updated": 1, "rows_tagged": 1}
    trip = Trip.objects.get()
    assert trip.name == "Tokyo with friends"
    assert trip.auto_name == "Japan, Aug 2026"
    assert trip.start == SEP - timedelta(days=1)
    assert _trip_of(early) == trip.id


def test_unedited_name_follows_auto_name() -> None:
    _home()
    a = _account()
    _japan(a)
    _run()
    _txn(a, SEP - timedelta(days=1), "JP")
    _run()
    trip = Trip.objects.get()
    assert trip.name == trip.auto_name == "Japan, Aug 2026"


def test_locked_row_keeps_trip() -> None:
    _home()
    a = _account()
    _japan(a)
    manual = TripFactory.create(name="By hand", start=date(2026, 1, 1), source="manual")
    on_manual = _txn(a, SEP + timedelta(days=1), "JP", trip=manual, trip_locked=True)
    untripped = _txn(a, SEP + timedelta(days=1), "JP", trip_locked=True)
    _run()
    auto = Trip.objects.get(source="auto")
    assert _trip_of(on_manual) == manual.id
    assert _trip_of(untripped) is None
    assert auto.transactions.count() == 3


def test_row_on_manual_trip_not_reassigned() -> None:
    _home()
    a = _account()
    _japan(a)
    manual = TripFactory.create(name="By hand", start=date(2026, 1, 1), source="manual")
    row = _txn(a, SEP + timedelta(days=1), "JP", trip=manual)
    _run()
    assert _trip_of(row) == manual.id


def test_manual_trip_covering_span_gets_no_auto_twin() -> None:
    _home()
    a = _account()
    manual = TripFactory.create(name="By hand", start=SEP, source="manual")
    jp = _japan(a)
    Transaction.objects.filter(id__in=[r.id for r in jp]).update(trip=manual)
    blank = _txn(a, SEP + timedelta(days=1))
    counts = _run()
    assert counts == ZERO
    assert list(Trip.objects.values_list("id", flat=True)) == [manual.id]
    assert _trip_of(blank) is None


def test_renamed_trip_back_after_a_gap_gets_no_twin() -> None:
    _home()
    a = _account()
    jp = _japan(a)
    _run()
    Trip.objects.update(name="Tokyo", name_edited=True)
    ids = [r.id for r in jp]
    Transaction.objects.filter(id__in=ids).update(flow_kind="transfer")
    assert _run() == {**ZERO, "trips_updated": 1}
    Transaction.objects.filter(id__in=ids).update(flow_kind="spend")
    assert _run() == ZERO
    trip = Trip.objects.get()
    assert (trip.name, trip.source) == ("Tokyo", "manual")
    assert trip.transactions.count() == 3


def test_span_with_nothing_to_tag_creates_no_trip() -> None:
    _home()
    a = _account()
    jp = _japan(a)
    Transaction.objects.filter(id__in=[r.id for r in jp]).update(trip_locked=True)
    assert _run() == ZERO
    assert not Trip.objects.exists()


def test_small_manual_trip_inside_span_does_not_hide_it() -> None:
    _home()
    a = _account()
    jp = _japan(a)
    dinner = TripFactory.create(name="Work dinner", start=SEP, source="manual")
    Transaction.objects.filter(id=jp[0].id).update(trip=dinner)
    counts = _run()
    assert counts == {**ZERO, "trips_created": 1, "rows_tagged": 2}
    assert _trip_of(jp[0]) == dinner.id


def test_undetected_auto_trip_removed_unless_edited() -> None:
    _home()
    a = _account()
    plain = TripFactory.create(name="Plain", auto_name="Plain", start=SEP, source="auto")
    edited = TripFactory.create(name="Mine", start=SEP, source="auto", name_edited=True)
    locked = TripFactory.create(name="Held", auto_name="Held", start=SEP, source="auto")
    plain_row = _txn(a, SEP, "GB", trip=plain)
    edited_row = _txn(a, SEP, "GB", trip=edited)
    locked_row = _txn(a, SEP, "GB", trip=locked, trip_locked=True)
    other_row = _txn(a, SEP, "GB", trip=locked)
    counts = _run()
    assert counts == {**ZERO, "trips_updated": 2, "trips_removed": 1, "rows_untagged": 1}
    assert not Trip.objects.filter(id=plain.id).exists()
    assert _trip_of(plain_row) is None
    assert Trip.objects.get(id=edited.id).source == "manual"
    assert Trip.objects.get(id=locked.id).source == "manual"
    assert _trip_of(edited_row) == edited.id
    assert _trip_of(locked_row) == locked.id
    assert _trip_of(other_row) == locked.id


def test_moved_auto_trip_untags_rows_outside_span() -> None:
    _home()
    a = _account()
    jp = _japan(a)
    _run()
    trip = Trip.objects.get()
    # The first day turns out to be a transfer: the trip shrinks and drops the row.
    Transaction.objects.filter(id=jp[0].id).update(flow_kind="transfer")
    _txn(a, SEP + timedelta(days=3), "JP")
    counts = _run()
    assert counts == {**ZERO, "trips_updated": 1, "rows_tagged": 1, "rows_untagged": 1}
    assert Trip.objects.get().id == trip.id
    assert Trip.objects.get().start == SEP + timedelta(days=1)
    assert _trip_of(jp[0]) is None


def test_no_residence_does_nothing() -> None:
    a = _account()
    jp = _japan(a)
    assert _run() == {**ZERO, "no_residence": 1}
    assert not Trip.objects.exists()
    assert _trip_of(jp[0]) is None


def test_move_between_residences() -> None:
    _home("GB")
    _home("FR", since=date(2026, 10, 1))
    a = _account()
    before = [_txn(a, SEP + timedelta(days=i), "FR") for i in range(3)]
    for i in (3, 4):
        _txn(a, SEP + timedelta(days=i), "GB")
    after = [_txn(a, date(2026, 10, 5) + timedelta(days=i), "FR") for i in range(3)]
    counts = _run()
    assert counts["trips_created"] == 1
    trip = Trip.objects.get()
    assert trip.name == "France, Sep 2026"
    assert all(_trip_of(r) == trip.id for r in before)
    assert all(_trip_of(r) is None for r in after)


def test_non_spend_rows_ignored() -> None:
    _home()
    a = _account()
    moved = [
        _txn(a, SEP + timedelta(days=i), "JP", flow_kind="transfer", amount=-5000) for i in range(3)
    ]
    pending = [_txn(a, SEP + timedelta(days=i), "JP", status="pending") for i in range(3)]
    assert _run() == ZERO
    assert not Trip.objects.exists()
    assert all(_trip_of(r) is None for r in [*moved, *pending])


def test_scoped_run_leaves_other_trips() -> None:
    _home()
    mine, other = _account(), _account()
    _japan(mine, start=date(2026, 6, 1))
    stale = TripFactory.create(name="Stale", auto_name="Stale", start=SEP, source="auto")
    other_row = _txn(other, SEP, "GB", trip=stale)
    counts = _run(connection_ids=(mine.connection_id,))
    assert counts == {**ZERO, "trips_created": 1, "rows_tagged": 3}
    assert Trip.objects.filter(id=stale.id, source="auto").exists()
    assert _trip_of(other_row) == stale.id
    # Unscoped, the same trip is no longer detected and goes.
    _run()
    assert not Trip.objects.filter(id=stale.id).exists()


def test_scoped_run_reads_only_its_rows() -> None:
    _home()
    mine, other = _account(), _account()
    _txn(mine, SEP, "JP")
    _txn(other, SEP + timedelta(days=1), "JP")
    assert _run(connection_ids=(mine.connection_id,)) == ZERO
    assert not Trip.objects.exists()


def test_spans_match_the_trip_they_overlap_most() -> None:
    _home()
    a = _account()
    _japan(a)
    _japan(a, start=date(2026, 10, 1))
    _run()
    sep, oct_ = Trip.objects.order_by("start")
    # Swap the stored dates so each span's best overlap is the other trip's id.
    Trip.objects.filter(id=sep.id).update(start=date(2026, 10, 2), end=date(2026, 10, 3))
    Trip.objects.filter(id=oct_.id).update(start=SEP, end=SEP)
    _run()
    assert Trip.objects.get(id=oct_.id).start == SEP
    assert Trip.objects.get(id=sep.id).start == date(2026, 10, 1)
    assert Trip.objects.count() == 2


def _twin(name: str, **kw: Any) -> Trip:
    """An auto trip on exactly the Japan span's days, so two of them tie on overlap."""
    return TripFactory.create(
        name=name,
        auto_name="Japan, Sep 2026",
        start=SEP,
        end=SEP + timedelta(days=2),
        countries=["JP"],
        **kw,
    )


def test_overlap_tie_goes_to_the_trip_holding_more_of_the_span() -> None:
    _home()
    jp = _japan(_account())
    # The lower id holds one row. The other, renamed by Eddie, holds two.
    lower = _twin("Japan, Sep 2026", source="auto")
    mine = _twin("Tokyo", source="auto", name_edited=True)
    Transaction.objects.filter(id=jp[0].id).update(trip=lower)
    Transaction.objects.filter(id__in=[jp[1].id, jp[2].id]).update(trip=mine)
    counts = _run()
    assert counts == {**ZERO, "trips_removed": 1, "rows_tagged": 1}
    assert list(Trip.objects.values_list("id", "source", "name")) == [(mine.id, "auto", "Tokyo")]
    assert {_trip_of(r) for r in jp} == {mine.id}


def test_full_tie_still_goes_to_the_lower_id() -> None:
    _home()
    jp = _japan(_account())
    lower = _twin("Japan, Sep 2026", source="auto")
    higher = _twin("Japan, Sep 2026", source="auto")
    Transaction.objects.filter(id=jp[0].id).update(trip=lower)
    Transaction.objects.filter(id=jp[1].id).update(trip=higher)
    assert _run() == {**ZERO, "trips_removed": 1, "rows_tagged": 2}
    assert list(Trip.objects.values_list("id", flat=True)) == [lower.id]
    assert {_trip_of(r) for r in jp} == {lower.id}


def test_more_overlap_beats_more_rows() -> None:
    _home()
    jp = _japan(_account())
    near = _twin("Japan, Sep 2026", source="auto")
    far = TripFactory.create(
        name="Japan, Sep 2026", auto_name="Japan, Sep 2026", start=SEP, end=SEP, source="auto"
    )
    Transaction.objects.filter(id__in=[jp[0].id, jp[1].id]).update(trip=far)
    _run()
    assert list(Trip.objects.values_list("id", flat=True)) == [near.id]
    assert {_trip_of(r) for r in jp} == {near.id}


def test_open_trip_has_no_end(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(timezone, "localdate", lambda *a, **k: TODAY)
    _home()
    a = _account()
    rows = [_txn(a, TODAY - timedelta(days=i), "JP") for i in (2, 1)]
    result = TripsStage().run(StageContext())
    assert (result.name, result.ok) == ("trips", True)
    assert dict(result.counts) == {**ZERO, "trips_created": 1, "rows_tagged": 2}
    trip = Trip.objects.get()
    assert (trip.start, trip.end) == (TODAY - timedelta(days=2), None)
    assert all(_trip_of(r) == trip.id for r in rows)


def test_residence_rejects_unknown_country() -> None:
    with pytest.raises(ValidationError):
        Residence(country="ZZ", since=date(2020, 1, 1)).full_clean()
    Residence(country="GB", since=date(2020, 1, 1)).full_clean()


def test_residence_country_checked_in_the_database() -> None:
    with pytest.raises(IntegrityError), transaction.atomic():
        ResidenceFactory.create(country="gb", since=date(2020, 1, 1))


def test_admin_name_change_marks_edited(client: Client) -> None:
    user = UserFactory.create(is_staff=True, is_superuser=True)
    client.force_login(user)
    trip = TripFactory.create(
        name="Japan, Sep 2026", auto_name="Japan, Sep 2026", start=SEP, source="auto"
    )
    url = f"/admin/ledger/trip/{trip.id}/change/"
    form = {"name": "Japan, Sep 2026", "start": "2026-09-01", "end": "", "countries": "JP"}
    form["source"] = "auto"
    response = client.post(url, form)
    assert response.status_code == 302
    assert Trip.objects.get(id=trip.id).name_edited is False
    response = client.post(url, {**form, "name": "Tokyo"})
    assert response.status_code == 302
    trip.refresh_from_db()
    assert (trip.name, trip.name_edited) == ("Tokyo", True)


def _locked_japan() -> tuple[Trip, list[Transaction]]:
    """A detected Japan trip, then Eddie locks two of its three rows where they are."""
    _home()
    jp = _japan(_account())
    _run()
    trip = Trip.objects.get()
    Transaction.objects.filter(id__in=[jp[0].id, jp[1].id]).update(trip_locked=True)
    return trip, jp


def test_mostly_locked_auto_trip_stays_the_same_auto_trip() -> None:
    trip, jp = _locked_japan()
    assert _run() == ZERO
    assert list(Trip.objects.values_list("id", "source")) == [(trip.id, "auto")]
    assert {_trip_of(r) for r in jp} == {trip.id}


def test_auto_trip_with_every_row_locked_still_follows_its_span() -> None:
    trip, jp = _locked_japan()
    Transaction.objects.filter(id=jp[2].id).update(trip_locked=True)
    _txn(jp[0].account, SEP - timedelta(days=1), "JP")
    counts = _run()
    assert counts == {**ZERO, "trips_updated": 1, "rows_tagged": 1}
    assert list(Trip.objects.values_list("id", "source")) == [(trip.id, "auto")]
    trip.refresh_from_db()
    assert trip.start == SEP - timedelta(days=1)


def test_span_split_across_auto_and_manual_follows_the_bigger_side() -> None:
    trip, jp = _locked_japan()
    manual = TripFactory.create(name="By hand", start=SEP, source="manual")
    Transaction.objects.filter(id=jp[2].id).update(trip=manual, trip_locked=True)
    assert _run() == ZERO
    assert set(Trip.objects.values_list("id", "source")) == {
        (trip.id, "auto"),
        (manual.id, "manual"),
    }
    assert _trip_of(jp[2]) == manual.id


def test_span_mostly_on_manual_keeps_auto_trip_as_manual_and_adds_no_twin() -> None:
    trip, jp = _locked_japan()
    manual = TripFactory.create(name="By hand", start=SEP, source="manual")
    Transaction.objects.filter(id__in=[jp[1].id, jp[2].id]).update(trip=manual, trip_locked=True)
    assert _run() == {**ZERO, "trips_updated": 1}
    assert set(Trip.objects.values_list("id", "source")) == {
        (trip.id, "manual"),
        (manual.id, "manual"),
    }
    assert _trip_of(jp[0]) == trip.id


def test_rows_on_an_edited_auto_trip_that_turns_manual_do_not_make_a_twin() -> None:
    _home()
    a = _account()
    jp = _japan(a)
    # An auto trip Eddie renamed, dated away from the span, so the span can't pair with it.
    elsewhere = TripFactory.create(
        name="Mine", auto_name="Japan, Jan 2026", start=date(2026, 1, 5), source="auto"
    )
    Trip.objects.filter(id=elsewhere.id).update(name_edited=True, end=date(2026, 1, 7))
    Transaction.objects.filter(id__in=[r.id for r in jp]).update(trip=elsewhere)
    assert _run() == {**ZERO, "trips_updated": 1}
    assert list(Trip.objects.values_list("id", "source")) == [(elsewhere.id, "manual")]
    assert {_trip_of(r) for r in jp} == {elsewhere.id}


def test_rows_on_a_plain_auto_trip_elsewhere_still_move() -> None:
    _home()
    a = _account()
    jp = _japan(a)
    elsewhere = TripFactory.create(
        name="Japan, Jan 2026",
        auto_name="Japan, Jan 2026",
        start=date(2026, 1, 5),
        end=date(2026, 1, 7),
        source="auto",
    )
    Transaction.objects.filter(id__in=[r.id for r in jp]).update(trip=elsewhere)
    counts = _run()
    assert counts == {**ZERO, "trips_created": 1, "trips_removed": 1, "rows_tagged": 3}
    trip = Trip.objects.get()
    assert trip.id != elsewhere.id
    assert {_trip_of(r) for r in jp} == {trip.id}


@pytest.mark.django_db(transaction=True)
def test_rename_landing_mid_run_keeps_the_new_name(monkeypatch: pytest.MonkeyPatch) -> None:
    import threading

    from django.db import connection

    import ledger.services.trips as stage

    _home()
    a = _account()
    _japan(a)
    trip = TripFactory.create(name="Old name", auto_name="Old name", start=SEP, source="auto")
    renamed = threading.Event()

    def rename() -> None:
        try:
            # What TripAdmin.save_model writes for a rename, from its own connection.
            Trip.objects.filter(id=trip.id).update(name="Tokyo", name_edited=True)
            renamed.set()
        finally:
            connection.close()

    real = stage._candidates
    renamer = threading.Thread(target=rename)

    def candidates_then_rename(ctx: StageContext) -> list[Trip]:
        found = real(ctx)  # the stage has read the trip, name_edited still False
        renamer.start()
        # The rename has to wait for the stage's row lock, so it can't land before the write.
        assert not renamed.wait(0.5), "the rename landed while the stage held the trip"
        return found

    monkeypatch.setattr(stage, "_candidates", candidates_then_rename)
    _run()
    renamer.join(5)
    assert renamed.is_set()
    trip.refresh_from_db()
    assert (trip.name, trip.name_edited, trip.auto_name) == ("Tokyo", True, "Japan, Sep 2026")


# --- lock order (#348) ----------------------------------------------------------------------


class _Undo(Exception):
    pass


def test_the_stage_locks_every_row_it_writes_in_one_statement_debits_first() -> None:
    """One update per trip locks rows in whatever order each reaches them, and can deadlock
    against an edit locking the same rows debits first (`ledger.locking`). So the rows it
    tags and untags, and the rows on the trips it deletes, are locked together first."""
    _home()
    a = _account()
    stale = TripFactory.create(source="auto", start=date(2026, 10, 1), end=date(2026, 10, 3))
    left = _txn(a, date(2026, 10, 2), "GB", trip=stale)
    jp = _japan(a)

    counts: dict[str, int] = {}
    # Rolled back, so the lock query can be run again on the rows it saw.
    with (
        CaptureQueriesContext(connection) as ctx,
        contextlib.suppress(_Undo),
        transaction.atomic(),
    ):
        counts = _run()
        raise _Undo
    assert counts == {
        **ZERO,
        "trips_created": 1,
        "trips_removed": 1,
        "rows_tagged": 3,
        "rows_untagged": 1,
    }

    rows = row_locks(ctx.captured_queries)
    assert len(rows) == 1, rows
    assert re.search(DEBITS_FIRST_LOCK, rows[0]), rows[0]
    assert rows_locked_by(rows[0]) == {left.id, *(r.id for r in jp)}


def test_a_row_eddie_locks_after_the_read_keeps_his_trip(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The stage reads its rows without locks. A row Eddie locks to a trip before the
    stage's lock is decided again under it, and left as he set it."""
    import ledger.services.trips as stage

    _home()
    a = _account()
    jp = _japan(a)
    mine = TripFactory.create(source="manual", start=SEP, end=SEP)
    real = stage._candidates

    def candidates_after_an_edit(ctx: StageContext) -> list[Trip]:
        Transaction.objects.filter(id=jp[0].id).update(trip=mine, trip_locked=True)
        return real(ctx)

    monkeypatch.setattr(stage, "_candidates", candidates_after_an_edit)
    counts = _run()

    assert counts["rows_tagged"] == 2
    got = Transaction.objects.get(id=jp[0].id)
    assert (got.trip_id, got.trip_locked) == (mine.id, True)


@pytest.mark.django_db(transaction=True)
def test_a_row_locked_to_a_dying_trip_after_the_read_keeps_the_trip(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The stage decides which auto trips to delete from an unlocked read. Eddie locks a row
    on one of them before the stage locks that trip's rows, from his own connection. The
    trip survives as manual, and the row keeps it, rather than the delete clearing it."""
    import threading

    import ledger.services.trips as stage

    _home()
    a = _account()
    stale = TripFactory.create(name="Stale", auto_name="Stale", start=SEP, source="auto")
    row = _txn(a, SEP, "GB", trip=stale)
    other = _txn(a, SEP + timedelta(days=1), "GB", trip=stale)
    real = stage._hold
    locked = threading.Event()

    def lock() -> None:
        try:
            # What locking a row in place writes, committed on its own connection.
            Transaction.objects.filter(id=row.id).update(trip_locked=True)
            locked.set()
        finally:
            connection.close()

    def edit_then_hold(writes: Any, to_delete: list[int]) -> Any:
        assert to_delete == [stale.id]  # the stage has already decided from its read
        editor = threading.Thread(target=lock)
        editor.start()
        editor.join(5)
        assert locked.is_set()
        return real(writes, to_delete)

    monkeypatch.setattr(stage, "_hold", edit_then_hold)
    counts = _run()

    assert counts == {**ZERO, "trips_updated": 1}
    assert list(Trip.objects.values_list("id", "source")) == [(stale.id, "manual")]
    got = Transaction.objects.get(id=row.id)
    assert (got.trip_id, got.trip_locked) == (stale.id, True)
    assert _trip_of(other) == stale.id
