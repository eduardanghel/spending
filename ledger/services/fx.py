"""Convert transactions and balance snapshots into the reporting currency (spec S4.5).

Rows already in `settings.REPORTING_CURRENCY`, and card rows whose own amount is in it, are
converted first and need no rate, so a Frankfurter outage still leaves them done. The
others use the cached ECB rate the pure rules in `ledger.domain.fx` pick; missing days are
fetched first. Logs carry counts and error codes, never amounts.
"""

import logging
from collections import Counter, defaultdict
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

import httpx
from django.conf import settings
from django.db import transaction
from django.db.models import F, Max, Min, Model, Q, QuerySet

from connections.connectors.base import ConnectorError
from connections.connectors.frankfurter import fetch_ecb_quotes
from connections.models import BalanceSnapshot
from ledger.domain.fx import MAX_AGE_DAYS, card_amount, pick_rate, rates_to
from ledger.locking import DEBITS_FIRST
from ledger.models import FxRate, Transaction
from ledger.pipeline import StageContext, StageResult
from spending.money import Money, convert

logger = logging.getLogger(__name__)

NAME = "fx"
_BATCH = 500
_ALWAYS_COUNTED = (
    "converted_same",
    "converted_card",
    "converted_ecb",
    "no_rate",
    "waiting",
    "kept",
    "rates_written",
)
_NONE = Transaction.FxSource.NONE.value
_ECB = Transaction.FxSource.ECB.value
_CARD = Transaction.FxSource.CARD.value


@dataclass(frozen=True)
class _Table:
    """What differs between the two kinds of row the stage converts."""

    model: type[Model]
    day: str  # the date a row's rate is picked for
    has_rate: bool  # whether rows record the rate and its source

    def objects(self) -> QuerySet[Any]:
        return self.model._default_manager.all()


_TRANSACTIONS = _Table(Transaction, "booked_on", has_rate=True)
_SNAPSHOTS = _Table(BalanceSnapshot, "as_of", has_rate=False)
_TABLES = (_TRANSACTIONS, _SNAPSHOTS)


def _weekdays(start: date, end: date) -> list[date]:
    days = (start + timedelta(days=n) for n in range((end - start).days + 1))
    return [d for d in days if d.weekday() < 5]


def _fetch(http: httpx.Client, start: date, end: date) -> tuple[int, date | None]:
    """Fetch the span of weekdays in [start, end] with no cached rate at all.

    Returns the rate rows written and the newest day the ECB published in what came back
    (None if nothing was fetched or published).
    """
    quote_currency = settings.REPORTING_CURRENCY
    cached = set(
        FxRate.objects.filter(quote_currency=quote_currency, date__range=(start, end))
        .values_list("date", flat=True)
        .distinct()
    )
    missing = [d for d in _weekdays(start, end) if d not in cached]
    if not missing:
        return 0, None
    quotes = fetch_ecb_quotes(http, missing[0], missing[-1])
    rows = [
        FxRate(date=day, currency=code, quote_currency=quote_currency, rate=rate)
        for (day, code), rate in rates_to(quotes, quote_currency).items()
    ]
    FxRate.objects.bulk_create(
        rows,
        update_conflicts=True,
        unique_fields=["date", "currency", "quote_currency"],
        update_fields=["rate"],
    )
    return len(rows), max((q.date for q in quotes), default=None)


def ensure_rates(http: httpx.Client, start: date, end: date) -> int:
    """Cache the ECB rates into the reporting currency for [start, end]. Returns rows written.

    Fetches nothing when every weekday in the range already has a rate. Raises
    `ConnectorError` when Frankfurter fails.
    """
    written, _ = _fetch(http, start, end)
    return written


def _scope(table: _Table, ctx: StageContext, held: Collection[int] | None = None) -> QuerySet[Any]:
    """The table's rows the stage may convert. With `held`, transactions only among those."""
    qs = table.objects()
    if held is not None and table is _TRANSACTIONS:
        qs = qs.filter(id__in=list(held))
    if ctx.connection_ids:
        qs = qs.filter(account__connection_id__in=ctx.connection_ids)
    # Rows still unconverted (or converted into an old setting) are always in scope, so a
    # row dated before the window still gets its rate. A window adds every row inside it.
    wanted = Q(amount_reporting__isnull=True) | ~Q(reporting_currency=settings.REPORTING_CURRENCY)
    if ctx.since is not None:
        inside = Q(**{f"{table.day}__gte": ctx.since})
        if ctx.until is not None:
            inside &= Q(**{f"{table.day}__lte": ctx.until})
        wanted |= inside
    return qs.filter(wanted)


def _hold(ctx: StageContext) -> list[int]:
    """Lock every transaction row the stage may convert, in one statement, debits first
    (`ledger.locking`), and return their ids.

    An update locks rows in whatever order it reaches them, which can deadlock against an
    edit locking the same rows in order. So every later write is kept to these rows, and
    one that only came into scope after the lock waits for the next run.
    """
    held = _scope(_TRANSACTIONS, ctx).select_for_update(of=("self",)).order_by(*DEBITS_FIRST)
    return list(held.values_list("id", flat=True))


def _convert_same(table: _Table, ctx: StageContext, held: Collection[int]) -> int:
    """Rows already in the reporting currency take their own amount. Returns the rows it
    changed: a window brings converted rows back into scope, and those already right
    aren't rewritten or counted."""
    reporting = settings.REPORTING_CURRENCY
    fields: dict[str, Any] = {"amount_reporting": F("amount"), "reporting_currency": reporting}
    done = Q(amount_reporting=F("amount"), reporting_currency=reporting)
    if table.has_rate:
        fields |= {"fx_rate": None, "fx_source": _NONE}
        done &= Q(fx_rate__isnull=True, fx_source=_NONE)
    rows = _scope(table, ctx, held).filter(currency=reporting).exclude(done)
    return int(rows.update(**fields))


def _convert_card(ctx: StageContext, held: Collection[int]) -> int:
    """Rows whose own card amount is in the reporting currency take it, with no rate.

    Returns the rows it changed. A window brings converted rows back into scope, and
    those that already hold the same values aren't rewritten or counted.
    """
    reporting = settings.REPORTING_CURRENCY
    rows = (
        _scope(_TRANSACTIONS, ctx, held)
        .filter(original_currency=reporting)
        .exclude(currency=reporting)
        .order_by("id")
    )
    changed: list[Transaction] = []
    for row in rows:
        original = Money(row.original_amount, row.original_currency)
        result = card_amount(Money(row.amount, row.currency), original, reporting)
        if result is None:
            continue
        before = _state(_TRANSACTIONS, row)
        row.amount_reporting, row.fx_rate = result
        row.reporting_currency, row.fx_source = reporting, _CARD
        if _state(_TRANSACTIONS, row) != before:
            changed.append(row)
    fields = ["amount_reporting", "reporting_currency", "fx_rate", "fx_source"]
    Transaction.objects.bulk_update(changed, fields, batch_size=_BATCH)
    return len(changed)


def _foreign(
    table: _Table, ctx: StageContext, held: Collection[int] | None = None
) -> QuerySet[Any]:
    reporting = settings.REPORTING_CURRENCY
    qs = _scope(table, ctx, held).exclude(currency=reporting)
    if table.has_rate:
        # A card-scheme rate is the statement's own number: the ECB never replaces it.
        qs = qs.exclude(fx_source=_CARD, reporting_currency=reporting)
        # A row whose own amount is in the reporting currency takes that, never a rate.
        # A zero on either side has no usable implied rate, so `card_amount` refuses it:
        # that row goes to the ECB.
        qs = qs.exclude(Q(original_currency=reporting) & ~Q(amount=0) & ~Q(original_amount=0))
    return qs.order_by("id")


@dataclass
class _Rates:
    by_currency: dict[str, dict[date, Decimal]]
    latest: dict[str, date]  # the newest day each currency was published
    published_through: date | None  # the newest day anything was published

    def waiting(self, day: date) -> bool:
        return self.published_through is None or self.published_through < day


def _load_rates(currencies: set[str], start: date, end: date, fetched: date | None) -> _Rates:
    quote_currency = settings.REPORTING_CURRENCY
    by_currency: dict[str, dict[date, Decimal]] = defaultdict(dict)
    window = FxRate.objects.filter(
        quote_currency=quote_currency, currency__in=currencies, date__range=(start, end)
    )
    for code, day, rate in window.values_list("currency", "date", "rate"):
        by_currency[code][day] = rate
    newest = (
        FxRate.objects.filter(quote_currency=quote_currency, currency__in=currencies)
        .values("currency")
        .annotate(newest=Max("date"))
    )
    latest = {row["currency"]: row["newest"] for row in newest}
    cached: date | None = FxRate.objects.filter(quote_currency=quote_currency).aggregate(
        newest=Max("date")
    )["newest"]
    published = max((d for d in (cached, fetched) if d is not None), default=None)
    return _Rates(dict(by_currency), latest, published)


def _state(table: _Table, row: Any) -> tuple[Any, ...]:
    if table.has_rate:
        return (row.amount_reporting, row.reporting_currency, row.fx_rate, row.fx_source)
    return (row.amount_reporting, row.reporting_currency)


def _set(table: _Table, row: Any, amount: int | None, rate: Decimal | None) -> None:
    row.amount_reporting = amount
    row.reporting_currency = settings.REPORTING_CURRENCY if amount is not None else ""
    if table.has_rate:
        row.fx_rate = rate
        row.fx_source = _ECB if amount is not None else ""


def _convert_foreign(
    table: _Table, rows: Sequence[Any], rates: _Rates, counts: Counter[str]
) -> None:
    reporting = settings.REPORTING_CURRENCY
    changed: list[Any] = []
    for row in rows:
        day: date = getattr(row, table.day)
        before = _state(table, row)
        rate = pick_rate(
            rates.by_currency.get(row.currency, {}),
            day,
            latest_published=rates.latest.get(row.currency),
            max_age_days=MAX_AGE_DAYS,
        )
        if rate is not None:
            _set(table, row, convert(Money(row.amount, row.currency), rate, reporting).minor, rate)
            if _state(table, row) != before:  # counted, like the others, only if it changed
                counts["converted_ecb"] += 1
        elif row.reporting_currency == reporting:
            # Converted into the current setting before, and no rate to redo it now (only
            # a backfill gets here): keep what it has rather than lose it.
            counts["kept"] += 1
        else:
            # Unconverted, or converted into an old setting: either way it now reads as
            # unconverted, so nothing mistakes an old currency's amount for this one's.
            _set(table, row, None, None)
            counts["waiting" if rates.waiting(day) else "no_rate"] += 1
        if _state(table, row) != before:
            changed.append(row)
    fields = ["amount_reporting", "reporting_currency"]
    if table.has_rate:
        fields += ["fx_rate", "fx_source"]
    table.model._default_manager.bulk_update(changed, fields, batch_size=_BATCH)


def _foreign_span(ctx: StageContext) -> tuple[date, date] | None:
    """The first and last day of every row that needs a rate, or None if there are none."""
    firsts: list[date] = []
    lasts: list[date] = []
    for table in _TABLES:
        span = _foreign(table, ctx).aggregate(first=Min(table.day), last=Max(table.day))
        if span["first"] is not None:
            firsts.append(span["first"])
            lasts.append(span["last"])
    return (min(firsts), max(lasts)) if firsts else None


def convert_to_reporting(ctx: StageContext, *, http: httpx.Client, today: date) -> StageResult:
    counts: Counter[str] = Counter(dict.fromkeys(_ALWAYS_COUNTED, 0))
    ok = True
    fetched: date | None = None
    span = _foreign_span(ctx)
    if span is not None:
        first, last = span[0] - timedelta(days=MAX_AGE_DAYS), span[1]
        # Up to today, so a waiting row sees the first publication after its day. A windowed
        # run (a backfill) stops at its window's end.
        end = today if ctx.until is None else min(ctx.until, today)
        # The fetch is a network call, so it runs before the transaction opens.
        try:
            written, fetched = _fetch(http, first, end)
            counts["rates_written"] += written
        except ConnectorError as exc:
            logger.error("fx rate fetch failed: %s", exc)
            ok = False

    # One transaction for every write, so a failure leaves nothing half converted.
    with transaction.atomic():
        held = _hold(ctx)
        for table in _TABLES:
            counts["converted_same"] += _convert_same(table, ctx, held)
        counts["converted_card"] += _convert_card(ctx, held)
        foreign = {table: list(_foreign(table, ctx, held)) for table in _TABLES}
        currencies = {row.currency for rows in foreign.values() for row in rows}
        if span is not None and currencies:
            rates = _load_rates(currencies, first, last, fetched)
            for table, rows in foreign.items():
                _convert_foreign(table, rows, rates, counts)
    return StageResult(NAME, ok=ok, counts=dict(counts))
