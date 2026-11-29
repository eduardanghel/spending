"""Find recurring payments in a merchant's charge history. Pure Python: no Django imports.

A series is a chain of charges at a steady interval (weekly, monthly, quarterly or yearly,
give or take a few days) whose amounts stay within 10% of the chain's running median.
Money is whole minor units and all comparisons are exact integer maths (spec S4.6).
"""

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from ledger.domain.rules import fold

INTERVALS = (7, 30, 91, 365)
TOLERANCE_DAYS = 3
AMOUNT_TOLERANCE = Decimal("0.10")
PRICE_RISE = Decimal("0.05")
MIN_CHARGES = 3
MIN_CHARGES_ANNUAL = 2
_ANNUAL = 365

# Percent bounds as exact integers, derived from the Decimals so they cannot drift apart.
_LOW = int((1 - AMOUNT_TOLERANCE) * 100)
_HIGH = int((1 + AMOUNT_TOLERANCE) * 100)
_RISE = int((1 + PRICE_RISE) * 100)


@dataclass(frozen=True, slots=True)
class Charge:
    day: date
    amount: int  # positive minor units: the charge's size


@dataclass(frozen=True, slots=True)
class Series:
    merchant: str  # as passed in; the caller folds it
    currency: str
    interval_days: int
    charges: tuple[Charge, ...]
    typical_amount: int  # lower median of the last three charges
    last_seen: date
    price_rise: tuple[int, int] | None  # (old typical, new amount) when over 5% up


def _median(amounts: Sequence[int]) -> int:
    """Lower median: the middle value, or the smaller of the middle two."""
    return sorted(amounts)[(len(amounts) - 1) // 2]


def _fits(amount: int, median: int) -> bool:
    return median * _LOW <= amount * 100 <= median * _HIGH


def _collapse(charges: Sequence[Charge], today: date) -> list[Charge]:
    """Drop charges after today, keep the larger of any same-day pair, sort by day."""
    biggest: dict[date, int] = {}
    for c in charges:
        if c.day <= today and c.amount > biggest.get(c.day, 0):
            biggest[c.day] = c.amount
    return [Charge(day, amount) for day, amount in sorted(biggest.items())]


def _chain(charges: Sequence[Charge], start: int, interval: int) -> list[Charge]:
    chain = [charges[start]]
    for c in charges[start + 1 :]:
        gap = (c.day - chain[-1].day).days
        if gap < interval - TOLERANCE_DAYS:
            continue
        if gap > interval + TOLERANCE_DAYS:
            break
        if _fits(c.amount, _median([x.amount for x in chain])):
            chain.append(c)
    return chain


def _qualifies(chain: Sequence[Charge], interval: int) -> bool:
    need = MIN_CHARGES_ANNUAL if interval == _ANNUAL else MIN_CHARGES
    return len(chain) >= need


def _best(
    charges: Sequence[Charge], intervals: Sequence[int], today: date
) -> tuple[int, list[Charge]] | None:
    """Pick the chain still running, then longest, shorter interval, latest end, earliest start.

    Live chains win first so that an old, longer chain that has ended (after a pause, a
    late charge or a big price change) cannot hide the one that is still being charged.
    """
    best: tuple[tuple[bool, int, int, int, int], int, list[Charge]] | None = None
    for interval in intervals:
        for start in range(len(charges)):
            chain = _chain(charges, start, interval)
            if not _qualifies(chain, interval):
                continue
            key = (
                is_overdue(chain[-1].day, interval, today),
                -len(chain),
                interval,
                -chain[-1].day.toordinal(),
                chain[0].day.toordinal(),
            )
            if best is None or key < best[0]:
                best = (key, interval, chain)
    return None if best is None else (best[1], best[2])


def _series(merchant: str, currency: str, interval: int, chain: list[Charge]) -> Series:
    typical = _median([c.amount for c in chain[-3:]])
    rise: tuple[int, int] | None = None
    if len(chain) >= 2:
        base = _median([c.amount for c in chain[-4:-1]])
        if chain[-1].amount * 100 > base * _RISE:
            rise = (base, chain[-1].amount)
    return Series(merchant, currency, interval, tuple(chain), typical, chain[-1].day, rise)


def _without(charges: Sequence[Charge], chain: Sequence[Charge]) -> list[Charge]:
    used = {c.day for c in chain}
    return [c for c in charges if c.day not in used]


def detect(merchant: str, currency: str, charges: Sequence[Charge], *, today: date) -> list[Series]:
    """Find the recurring series in one merchant and currency's charges.

    At most one series per interval. The best chain (live chains first, then the longest)
    becomes a series and its charges are removed. Any further chains at that same interval
    are older runs of the same rhythm, so their charges are removed too, best first, rather
    than being read as a series at another interval. The search then repeats on what is
    left with the unused intervals. Sorted by interval.
    """
    remaining = _collapse(charges, today)
    intervals = list(INTERVALS)
    found: list[Series] = []
    while intervals:
        best = _best(remaining, intervals, today)
        if best is None:
            break
        interval, chain = best
        found.append(_series(merchant, currency, interval, chain))
        remaining = _without(remaining, chain)
        while (stale := _best(remaining, [interval], today)) is not None:
            remaining = _without(remaining, stale[1])
        intervals.remove(interval)
    return sorted(found, key=lambda s: s.interval_days)


def is_overdue(last_seen: date, interval_days: int, today: date) -> bool:
    """True when no charge has come for two intervals plus the tolerance."""
    return (today - last_seen).days > 2 * interval_days + TOLERANCE_DAYS


def is_ended(series: Series, today: date) -> bool:
    return is_overdue(series.last_seen, series.interval_days, today)


def new_charge_size(merchant: str, charges: Iterable[tuple[str, int]]) -> int | None:
    """The size of the charge that raised a subscription's price, if it is among `charges`.

    `merchant` is the subscription's folded merchant and `charges` are (raw merchant, size)
    pairs for the spend rows on the day of the rise in its currency. The largest size whose
    merchant folds to `merchant` wins; with none, the answer is None.
    """
    return max((size for name, size in charges if fold(name) == merchant), default=None)


def monthly_equivalent(typical_amount: int, interval_days: int) -> int:
    """Rough cost per 30-day month in minor units, rounded down. Integer maths only."""
    return typical_amount * 30 // interval_days
