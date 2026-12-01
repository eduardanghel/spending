"""Read layer for reports. Models and domain only (architecture section 3).

`reconcile` answers "do the numbers add up?" for any date range: totals per account and
overall, plus balance drift, which is how far the bank's own balances disagree with the
transactions we hold between two snapshots.
"""

from calendar import monthrange
from collections import defaultdict
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal

from django.conf import settings
from django.db.models import F, Q, QuerySet

from connections.models import Account, BalanceSnapshot
from ledger.domain.accounts import as_account_type
from ledger.domain.country import country_name
from ledger.domain.fx import MAX_AGE_DAYS
from ledger.domain.rules import fold
from ledger.domain.totals import (
    BOOKED,
    KeyedRow,
    SpendGroup,
    TotalRow,
    Totals,
    spend_by_key,
    totals,
)
from ledger.models import Category, FlowKind, FxRate, Transaction, Trip


@dataclass(frozen=True, slots=True)
class AccountReconciliation:
    account_id: int
    name: str
    institution: str
    currency: str
    totals: Totals
    native_net: int  # sum of booked amounts, account minor units
    opening: tuple[date, int] | None  # newest snapshot before start, else the first in range
    closing: tuple[date, int] | None  # newest snapshot on or before end
    drift: int | None  # closing - opening - sum of booked in (opening day, closing day]
    history_start: date | None
    connection_status: str


@dataclass(frozen=True, slots=True)
class Reconciliation:
    start: date
    end: date
    accounts: list[AccountReconciliation]
    overall: Totals


def reconcile(
    start: date, end: date, *, connection_ids: Sequence[int] | None = None
) -> Reconciliation:
    currency = settings.REPORTING_CURRENCY
    candidates = Account.objects.select_related("connection__institution")
    if connection_ids is not None:
        candidates = candidates.filter(connection_id__in=connection_ids)
    account_list = list(candidates)
    ids = [a.pk for a in account_list]
    account_types = {a.pk: as_account_type(a.type) for a in account_list}

    rows: dict[int, list[TotalRow]] = defaultdict(list)
    native_net: dict[int, int] = defaultdict(int)
    in_range = Transaction.objects.filter(
        account_id__in=ids, booked_on__gte=start, booked_on__lte=end
    ).values_list(
        "account_id",
        "amount_reporting",
        "reporting_currency",
        "amount",
        "flow_kind",
        "status",
        "needs_review",
    )
    for account_id, amount_reporting, reporting_currency, amount, kind, status, review in in_range:
        rows[account_id].append(
            TotalRow(
                amount_reporting,
                reporting_currency,
                amount,
                kind,
                status,
                review,
                account_type=account_types[account_id],
            )
        )
        if status == BOOKED:
            native_net[account_id] += amount

    included = [a for a in account_list if a.is_active or a.pk in rows]
    included.sort(key=lambda a: (a.connection.institution.name, a.name, a.pk))
    included_ids = [a.pk for a in included]

    snapshots: dict[int, list[tuple[date, int]]] = defaultdict(list)
    for account_id, as_of, amount in (
        BalanceSnapshot.objects.filter(account_id__in=included_ids, as_of__lte=end)
        .order_by("as_of")
        .values_list("account_id", "as_of", "amount")
    ):
        snapshots[account_id].append((as_of, amount))

    opening: dict[int, tuple[date, int]] = {}
    closing: dict[int, tuple[date, int]] = {}
    for account_id, snaps in snapshots.items():
        before = [s for s in snaps if s[0] < start]
        first = before[-1] if before else next((s for s in snaps if s[0] >= start), None)
        if first is not None:
            opening[account_id] = first
            closing[account_id] = snaps[-1]

    booked: dict[int, list[tuple[date, int]]] = defaultdict(list)
    if opening:
        earliest = min(day for day, _ in opening.values())
        for account_id, booked_on, amount in Transaction.objects.filter(
            account_id__in=list(opening),
            status=BOOKED,
            booked_on__gt=earliest,
            booked_on__lte=end,
        ).values_list("account_id", "booked_on", "amount"):
            booked[account_id].append((booked_on, amount))

    results: list[AccountReconciliation] = []
    for account in included:
        open_snap = opening.get(account.pk)
        close_snap = closing.get(account.pk)
        drift: int | None = None
        if open_snap is not None and close_snap is not None:
            between = sum(
                amount
                for booked_on, amount in booked.get(account.pk, [])
                if open_snap[0] < booked_on <= close_snap[0]
            )
            drift = close_snap[1] - open_snap[1] - between
        results.append(
            AccountReconciliation(
                account_id=account.pk,
                name=account.name,
                institution=account.connection.institution.name,
                currency=account.currency,
                totals=totals(rows.get(account.pk, []), currency=currency),
                native_net=native_net.get(account.pk, 0),
                opening=open_snap,
                closing=close_snap,
                drift=drift,
                history_start=account.history_start,
                connection_status=account.connection.status,
            )
        )

    every_row = [row for r in included_ids for row in rows.get(r, [])]
    return Reconciliation(start, end, results, totals(every_row, currency=currency))


# --- spending by merchant or country (spec Goals) -------------------------------------------

BREAKDOWNS = ("merchant", "country")


@dataclass(frozen=True, slots=True)
class SpendBreakdown:
    month: date
    by: str
    currency: str
    total: int  # the month's spend, which the groups add up to
    unconverted: int  # rows left out because they have no amount in `currency` yet
    groups: list[SpendGroup]


def spend_breakdown(month: date, *, by: str, today: date) -> SpendBreakdown:
    """Spend from the 1st of `month` up to today (or its last day), grouped by `by`.

    Merchants group by their folded name, so spelling and spacing don't split one shop.
    Countries group by ISO code. A blank merchant or country is its own group, key "",
    never guessed.
    """
    if by not in BREAKDOWNS:
        raise ValueError(f"by must be one of {BREAKDOWNS}, not {by!r}")
    currency = settings.REPORTING_CURRENCY
    end = min(today, month.replace(day=monthrange(month.year, month.month)[1]))
    values = Transaction.objects.filter(booked_on__gte=month, booked_on__lte=end).values_list(
        "amount_reporting",
        "reporting_currency",
        "amount",
        "flow_kind",
        "status",
        "needs_review",
        "account__type",
        by,
    )
    rows = [
        KeyedRow(
            amount_reporting,
            reporting_currency,
            amount,
            kind,
            status,
            review,
            account_type=as_account_type(account_type),
            key=fold(value) if by == "merchant" else value,
            name=value if by == "merchant" else country_name(value),
        )
        for (
            amount_reporting,
            reporting_currency,
            amount,
            kind,
            status,
            review,
            account_type,
            value,
        ) in values
    ]
    t = totals(rows, currency=currency)
    return SpendBreakdown(
        month=month,
        by=by,
        currency=currency,
        total=t.spend,
        unconverted=t.unconverted,
        groups=spend_by_key(rows, currency=currency),
    )


# --- review inbox (spec S4.4) ---------------------------------------------------------------

_WAITING = Q(category_review=True) | ~Q(review_reason="")


@dataclass(frozen=True, slots=True)
class ReviewRow:
    """A transaction waiting on Eddie, with the fields the inbox shows."""

    id: int
    booked_on: date
    merchant: str
    amount: int  # signed minor units of `currency`
    currency: str
    review_reason: str  # blank when only the category is waiting
    suggestion_id: int | None
    confidence: Decimal | None
    amount_reporting: int | None  # None until converted into the current reporting currency


def review_rows() -> list[ReviewRow]:
    """Every transaction waiting for a category or a transfer decision, once each."""
    rows = Transaction.objects.filter(_WAITING).values_list(
        "id",
        "booked_on",
        "merchant",
        "amount",
        "currency",
        "review_reason",
        "category_suggestion_id",
        "category_confidence",
        "amount_reporting",
        "reporting_currency",
    )
    reporting = settings.REPORTING_CURRENCY
    # A row converted into an old reporting currency reads as unconverted, as in totals.
    return [ReviewRow(*row[:-2], row[-2] if row[-1] == reporting else None) for row in rows]


def review_row_count() -> int:
    return Transaction.objects.filter(_WAITING).count()


def current_rates(currencies: Collection[str], today: date) -> dict[str, Decimal]:
    """The newest cached rate into the reporting currency for each of `currencies`.

    For amounts that belong to no single day, such as a subscription's typical charge or a
    debt projection. A rate counts if it is dated on or before `today` and at most
    `MAX_AGE_DAYS` older, as for a row booked today. A currency with none is left out, and
    so is the reporting currency itself, which needs no rate.
    """
    reporting = settings.REPORTING_CURRENCY
    wanted = set(currencies) - {reporting}
    if not wanted:
        return {}
    rows = (
        FxRate.objects.filter(
            quote_currency=reporting,
            currency__in=wanted,
            date__range=(today - timedelta(days=MAX_AGE_DAYS), today),
        )
        .order_by("currency", "-date")
        .values_list("currency", "rate")
    )
    rates: dict[str, Decimal] = {}
    for currency, rate in rows:
        rates.setdefault(currency, rate)
    return rates


def spend_on(day: date, currency: str) -> list[tuple[str, int]]:
    """(merchant, size) for each booked spend row on `day` in `currency`."""
    rows = Transaction.objects.filter(
        status=BOOKED, flow_kind=FlowKind.SPEND, amount__lt=0, booked_on=day, currency=currency
    ).values_list("merchant", "amount")
    return [(merchant, -amount) for merchant, amount in rows]


def transactions(
    *, category: int | None, account: int | None, trip: int | None, q: str
) -> QuerySet[Transaction]:
    """Rows for the app's list. Filters are ANDed. A parent category also matches its
    children, because the summary shows parents with their children rolled up. A trip also
    matches untagged refunds of its purchases, the same rows `trips` nets into its cost, so
    the list adds up to that cost. The caller orders and pages."""
    rows = Transaction.objects.select_related("account", "category", "trip")
    if category is not None:
        rows = rows.filter(Q(category_id=category) | Q(category__parent_id=category))
    if account is not None:
        rows = rows.filter(account_id=account)
    if trip is not None:
        rows = rows.filter(
            Q(trip_id=trip) | Q(trip__isnull=True, refund_of__original_txn__trip_id=trip)
        )
    q = q.strip()
    if q:
        rows = rows.filter(Q(merchant__icontains=q) | Q(description__icontains=q))
    return rows


# --- trips ----------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class TripLine:
    id: int
    name: str
    start: date
    end: date | None
    countries: list[str]
    spend: int
    currency: str
    unconverted: int


def trips() -> list[TripLine]:
    """Every trip, newest first, with spend in the reporting currency from `totals`.

    A refund of a trip purchase nets that trip's cost whenever it lands, since trips tag
    only spend rows. A refund tagged with a trip itself counts there, and only there.
    """
    currency = settings.REPORTING_CURRENCY
    fields = (
        "amount_reporting",
        "reporting_currency",
        "amount",
        "flow_kind",
        "status",
        "needs_review",
        "account__type",
    )
    rows: dict[int, list[TotalRow]] = defaultdict(list)
    tagged = Transaction.objects.filter(trip__isnull=False).values_list("trip_id", *fields)
    refunds = Transaction.objects.filter(
        trip__isnull=True, refund_of__original_txn__trip__isnull=False
    ).values_list("refund_of__original_txn__trip_id", *fields)
    for trip_id, reporting, reporting_cur, amount, kind, status, review, acc_type in (
        *tagged,
        *refunds,
    ):
        rows[trip_id].append(
            TotalRow(
                reporting,
                reporting_cur,
                amount,
                kind,
                status,
                review,
                account_type=as_account_type(acc_type),
            )
        )
    return [
        TripLine(
            id=t.pk,
            name=t.name,
            start=t.start,
            end=t.end,
            countries=list(t.countries),
            spend=(result := totals(rows.get(t.pk, []), currency=currency)).spend,
            currency=currency,
            unconverted=result.unconverted,
        )
        for t in Trip.objects.order_by("-start", "-id")
    ]


# --- category tree ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class CategoryTreeProblems:
    third_level: int
    is_spend_mismatch: int

    @property
    def any(self) -> bool:
        return bool(self.third_level or self.is_spend_mismatch)


def category_tree_problems() -> CategoryTreeProblems:
    """Count categories that break the tree rules spend totals rely on.

    The database refuses new breaks (migrations 0012 and 0014) but never re-checked rows
    written before them. A third-level category is one whose parent has a parent; a
    mismatch is a child whose is_spend differs from its parent's.
    """
    children = Category.objects.filter(parent__isnull=False)
    return CategoryTreeProblems(
        third_level=children.filter(parent__parent__isnull=False).count(),
        is_spend_mismatch=children.exclude(is_spend=F("parent__is_spend")).count(),
    )
