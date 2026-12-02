"""Find trips in booked spend and tag their rows (spec S4.7). Detection is in `ledger.domain`.

The stage owns auto trips only. It never touches a manual trip, a row on one, or a row
Eddie locked. A scoped run (`connection_ids`) reads only its own rows and handles only
the auto trips made entirely of them. Logs carry no transaction contents.
"""

from bisect import bisect_right
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Count, Q
from django.utils import timezone

from ledger.domain.trips import Span, country_counts, detect_trips, trip_name
from ledger.locking import DEBITS_FIRST
from ledger.models import FlowKind, Residence, Transaction, Trip
from ledger.pipeline import StageContext, StageResult
from spending.errors import SafeError

NAME = "trips"
NAME_MAX = 100  # Trip.name's max_length
_COUNTS = (
    "trips_created",
    "trips_updated",
    "trips_removed",
    "rows_tagged",
    "rows_untagged",
    "no_residence",
)


@dataclass(frozen=True)
class _Row:
    id: int
    booked_on: date
    country: str
    trip_id: int | None
    locked: bool


@dataclass
class _Found:
    span: Span
    rows: list[_Row] = field(default_factory=list)


def _home_lookup() -> tuple[list[date], list[str]] | None:
    found = list(Residence.objects.order_by("since").values_list("since", "country"))
    if not found:
        return None
    return [since for since, _ in found], [country for _, country in found]


def _overlap(span: Span, trip: Trip, today: date) -> int:
    """Days the span and the trip share, an open end counting as today."""
    end = min(span.end or today, trip.end or today)
    return max(0, (end - max(span.start, trip.start)).days + 1)


def _candidates(ctx: StageContext) -> list[Trip]:
    """The auto trips this run owns, row-locked so an admin rename can't land mid-run."""
    auto = Trip.objects.filter(source=Trip.Source.AUTO)
    if ctx.connection_ids:
        in_scope = Q(transactions__account__connection_id__in=ctx.connection_ids)
        ids = (
            auto.annotate(
                inside=Count("transactions", filter=in_scope),
                outside=Count("transactions", filter=~in_scope),
            )
            .filter(inside__gt=0, outside=0)
            .values("id")
        )
        auto = Trip.objects.filter(id__in=ids, source=Trip.Source.AUTO)
    # NO KEY UPDATE still blocks a rename, but not a row being pointed at the trip meanwhile
    # (its foreign key check takes KEY SHARE), which would deadlock with the stage's writes.
    return list(auto.select_for_update(no_key=True, of=("self",)).order_by("id"))


def _worth_pairing(
    rows: list[_Row], best: Trip | None, free: dict[int, Trip], owned: set[int], held: set[int]
) -> bool:
    """Whether a span should get an auto trip, or is already covered by trips Eddie kept.

    A row counts for the span when it is already on `best` (locked or not), or when this run
    will move it: unlocked, and off any trip or on an owned auto trip that can't turn manual.
    Every other row stays where it is. When those outnumber the rest, Eddie's trip already
    covers the span, and an auto twin would list the same days again, often with no rows.
    """

    def counts(r: _Row) -> bool:
        if best is not None and r.trip_id == best.id:
            return True
        if r.locked:
            return False
        if r.trip_id is None:
            return True
        if r.trip_id not in owned:
            return False
        # A free auto trip Eddie renamed or locked a row on turns manual if no later span
        # takes it, and keeps this row. Already paired, or plain, it gives the row up.
        trip = free.get(r.trip_id)
        return trip is None or not (trip.name_edited or trip.id in held)

    ours = sum(1 for r in rows if counts(r))
    return ours > 0 and ours > len(rows) - ours


def tag_trips(ctx: StageContext, *, today: date) -> StageResult:
    """Detect trips over all booked spend in scope and keep auto trips and rows in step."""
    counts: Counter[str] = Counter(dict.fromkeys(_COUNTS, 0))
    with transaction.atomic():
        lookup = _home_lookup()
        if lookup is None:
            counts["no_residence"] = 1
            return StageResult(NAME, ok=True, counts=dict(counts))
        sinces, homes = lookup

        def home_on(day: date) -> str | None:
            i = bisect_right(sinces, day)
            return homes[i - 1] if i else None

        scope = Transaction.objects.all()
        if ctx.connection_ids:
            scope = scope.filter(account__connection_id__in=ctx.connection_ids)
        fields = ("id", "booked_on", "country", "trip_id", "trip_locked")
        spend = [
            _Row(*values)
            for values in scope.filter(
                status=Transaction.Status.BOOKED, flow_kind=FlowKind.SPEND
            ).values_list(*fields)
        ]

        days: dict[date, set[str]] = {}
        for row in spend:
            if row.country:
                days.setdefault(row.booked_on, set()).add(row.country)
        spans = detect_trips({d: frozenset(c) for d, c in days.items()}, home_on, today=today)

        found = [_Found(span) for span in spans]
        for row in spend:
            if row.country and row.country == home_on(row.booked_on):
                continue
            for f in found:
                if row.booked_on >= f.span.start and (
                    f.span.end is None or row.booked_on <= f.span.end
                ):
                    f.rows.append(row)
                    break

        # Pair each span, oldest first, with the free auto trip it overlaps most. On a tie the
        # one holding more of its rows wins: a twin with fewer rows could leave too few rows
        # for the span to be worth pairing, and turn the other twin manual by mistake.
        candidates = _candidates(ctx)
        free = {t.id: t for t in candidates}
        owned = set(free)  # the auto trips this run may change, matched or not
        # Auto trips holding a locked row. Left unpaired, they turn manual and keep their rows.
        held = set(
            Transaction.objects.filter(trip_id__in=owned, trip_locked=True).values_list(
                "trip_id", flat=True
            )
        )
        trip_of: dict[int, int] = {}  # row id -> the trip it belongs to
        handled: set[int] = set()
        for f in found:
            holds = Counter(r.trip_id for r in f.rows)
            best: Trip | None = None
            best_key = (0, 0)
            for trip in free.values():  # ids ascending, so a full tie keeps the lower id
                key = (_overlap(f.span, trip, today), holds[trip.id])
                if key[0] > 0 and key > best_key:
                    best, best_key = trip, key
            if not _worth_pairing(f.rows, best, free, owned, held):
                continue
            countries = list(country_counts(r.country for r in f.rows))
            auto_name = trip_name((countries or list(f.span.countries))[0], f.span.start)
            if best is None:
                trip = Trip.objects.create(
                    source=Trip.Source.AUTO,
                    name=auto_name,
                    auto_name=auto_name,
                    start=f.span.start,
                    end=f.span.end,
                    countries=countries,
                )
                counts["trips_created"] += 1
            else:
                trip = free.pop(best.id)
                wanted = {
                    "start": f.span.start,
                    "end": f.span.end,
                    "countries": countries,
                    "auto_name": auto_name,
                }
                if not trip.name_edited:
                    wanted["name"] = auto_name
                changed = [k for k, v in wanted.items() if getattr(trip, k) != v]
                if changed:
                    for k in changed:
                        setattr(trip, k, wanted[k])
                    trip.save(update_fields=changed)
                    counts["trips_updated"] += 1
            handled.add(trip.id)
            for row in f.rows:
                trip_of[row.id] = trip.id

        # Auto trips no longer detected: kept as manual when Eddie touched them.
        to_delete: list[int] = []
        for trip in free.values():
            if trip.name_edited or trip.id in held:
                trip.source = Trip.Source.MANUAL
                trip.save(update_fields=["source"])
                counts["trips_updated"] += 1
            else:
                to_delete.append(trip.id)
        handled.update(to_delete)

        # Rows on a handled trip that aren't spend any more still need untagging.
        rows = {r.id: r for r in spend}
        for values in scope.filter(trip_id__in=handled).values_list(*fields):
            rows.setdefault(values[0], _Row(*values))

        writes: dict[int | None, list[int]] = {}
        for row in rows.values():
            if row.locked or (row.trip_id is not None and row.trip_id not in handled):
                continue
            target = trip_of.get(row.id)
            if target != row.trip_id:
                writes.setdefault(target, []).append(row.id)
        free_now, kept = _hold(writes, to_delete)
        # A trip Eddie locked a row on since the read turns manual, as `held` trips do.
        if kept:
            Trip.objects.filter(id__in=kept).update(source=Trip.Source.MANUAL)
            counts["trips_updated"] += len(kept)
            to_delete = [t for t in to_delete if t not in kept]
        now = timezone.now()
        for target, ids in writes.items():
            mine = [i for i in ids if i in free_now]
            written = Transaction.objects.filter(id__in=mine).update(trip_id=target, updated_at=now)
            counts["rows_tagged" if target is not None else "rows_untagged"] += written

        if to_delete:
            Trip.objects.filter(id__in=to_delete).delete()
            counts["trips_removed"] += len(to_delete)
    return StageResult(NAME, ok=True, counts=dict(counts))


def _hold(
    writes: Mapping[int | None, list[int]], to_delete: list[int]
) -> tuple[set[int], set[int]]:
    """Lock the rows the stage is about to tag or untag, and the rows on the trips it deletes,
    in one statement, debits first (`ledger.locking`). Returns the rows it may still write,
    and the trips in `to_delete` it must keep.

    The stage chose both from an unlocked read. A trip with a row Eddie has locked since is
    kept, with all its rows, so the delete can't clear his row's trip. Of the rest, the rows
    Eddie hasn't locked may be written.

    One update per trip locks rows in whatever order each reaches them, which can deadlock
    against an edit locking the same rows in order. Deleting a trip clears the trip of every
    row on it, so those rows are taken now too, rather than late.
    """
    wanted = Q(id__in=[i for ids in writes.values() for i in ids])
    if to_delete:
        wanted |= Q(trip_id__in=to_delete)
    locked = Transaction.objects.filter(wanted).select_for_update(of=("self",))
    rows = list(locked.order_by(*DEBITS_FIRST).values_list("id", "trip_id", "trip_locked"))
    dying = set(to_delete)
    kept = {trip for _, trip, trip_locked in rows if trip_locked and trip in dying}
    free = {i for i, trip, trip_locked in rows if not trip_locked and trip not in kept}
    return free, kept


class TripGone(SafeError):
    """The trip was deleted, most likely by the trips stage. The message holds its id only."""


class TripEditRefused(ValidationError):
    """Eddie's change, laid over the trip as it is now, doesn't validate.

    A subclass, so the admin can tell this apart from any other `ValidationError`.
    """


def edit_trip(trip_id: int, changes: Mapping[str, object]) -> Trip:
    """Write only the fields Eddie changed onto the trip as it is now, under a row lock.

    A form opened before a sync still holds the dates the sync has since replaced. Writing
    back just the changed fields keeps the sync's, and a new name is kept by the stage from
    then on. A trip the stage deleted meanwhile raises `TripGone` instead of coming back,
    and a change that no longer fits the trip raises `TripEditRefused`.
    """
    with transaction.atomic():
        trip = Trip.objects.select_for_update(no_key=True).filter(id=trip_id).first()
        if trip is None:
            raise TripGone(f"trip {trip_id} not found")
        fields = list(changes)
        for name, value in changes.items():
            setattr(trip, name, value)
        if "name" in changes:
            trip.name_edited = True
            fields.append("name_edited")
        if fields:
            try:
                trip.full_clean()
            except ValidationError as exc:
                raise TripEditRefused(exc) from exc
            trip.save(update_fields=fields)
    return trip


def rename_trip(trip_id: int, name: str) -> Trip:
    """Give a trip Eddie's own name. The stage keeps it from then on."""
    name = name.strip()
    if not name:
        raise ValidationError({"name": "A trip needs a name."})
    if len(name) > NAME_MAX:
        raise ValidationError({"name": "That name is too long."})
    with transaction.atomic():
        trip = Trip.objects.select_for_update(no_key=True).get(id=trip_id)
        trip.name = name
        trip.name_edited = True
        trip.save(update_fields=["name", "name_edited"])
    return trip
