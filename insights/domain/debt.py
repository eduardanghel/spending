"""Debt payoff projection (spec S4.10). Pure Python: stdlib only.

Money is int minor units, rates are `Decimal` annual percentages. Each month's interest
is rounded once, half-even, then the payment comes off. Months run by calendar month from
`today`, each date worked out from `today` (never chained) so 31 Jan + 1 is 28 Feb and
31 Jan + 2 is still 31 Mar.
"""

import calendar
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import ROUND_HALF_EVEN, Decimal

MAX_MONTHS = 600
PROMO_WARNING_DAYS = 60


@dataclass(frozen=True, slots=True)
class Terms:
    apr: Decimal | None
    promo_apr: Decimal | None
    promo_ends_on: date | None
    min_payment: int | None


@dataclass(frozen=True, slots=True)
class Projection:
    """`total_interest` is only meaningful when `payoff_on` is set."""

    payoff_on: date | None
    months: int | None
    balance_at_promo_end: int | None
    total_interest: int


def add_months(d: date, k: int) -> date:
    """`k` calendar months after `d`, with the day clamped to the month's length."""
    index = d.year * 12 + (d.month - 1) + k
    year, month = divmod(index, 12)
    month += 1
    return date(year, month, min(d.day, calendar.monthrange(year, month)[1]))


def _interest(balance: int, rate: Decimal) -> int:
    return int((Decimal(balance) * rate / Decimal(1200)).quantize(Decimal(1), ROUND_HALF_EVEN))


def project(owed: int, terms: Terms, monthly_payment: int | None, *, today: date) -> Projection:
    """Month-by-month payoff of `owed` at `monthly_payment`, through a promo rate change."""
    promo_ahead = (
        terms.promo_apr is not None
        and terms.promo_ends_on is not None
        and terms.promo_ends_on > today
    )
    if owed <= 0:
        return Projection(today, 0, 0 if promo_ahead else None, 0)

    payment = monthly_payment or 0
    final_rate = terms.apr if terms.apr is not None else Decimal(0)
    balance = owed
    total_interest = 0
    at_promo_end: int | None = owed if promo_ahead else None
    for k in range(1, MAX_MONTHS + 1):
        end = add_months(today, k)
        in_promo = (
            promo_ahead
            and terms.promo_apr is not None
            and terms.promo_ends_on is not None
            and end <= terms.promo_ends_on
        )
        rate = terms.promo_apr if in_promo and terms.promo_apr is not None else final_rate
        interest = _interest(balance, rate)
        if not in_promo and payment <= interest:
            return Projection(None, None, at_promo_end, total_interest)
        total_interest += interest
        balance = balance + interest - payment
        if in_promo:
            at_promo_end = max(balance, 0)
        if balance <= 0:
            return Projection(end, k, at_promo_end, total_interest)
    return Projection(None, None, at_promo_end, total_interest)


def monthly_rate(month_end_balances: Sequence[int]) -> int | None:
    """Average monthly paydown from owed amounts at consecutive month ends, oldest first.

    None when there is under two of them or the debt is not falling.
    """
    if len(month_end_balances) < 2:
        return None
    fall = month_end_balances[0] - month_end_balances[-1]
    if fall <= 0:
        return None
    average = Decimal(fall) / (len(month_end_balances) - 1)
    return int(average.quantize(Decimal(1), ROUND_HALF_EVEN))


def repayment(month_end_balances: Sequence[int], min_payment: int | None) -> int | None:
    """Observed paydown, or the minimum payment when there is no history to observe."""
    if len(month_end_balances) < 2:
        return min_payment
    return monthly_rate(month_end_balances)


def promo_warning(terms: Terms, today: date) -> bool:
    """True when the promo rate ends within the next 60 days (today included)."""
    if terms.promo_ends_on is None:
        return False
    return 0 <= (terms.promo_ends_on - today).days <= PROMO_WARNING_DAYS


def month_ends(today: date, n: int = 4) -> list[date]:
    """Last day of each of the `n` calendar months before today's month, oldest first."""
    first = today.replace(day=1)
    ends = []
    for _ in range(n):
        first = (first - timedelta(days=1)).replace(day=1)
        ends.append(first.replace(day=calendar.monthrange(first.year, first.month)[1]))
    return ends[::-1]


def carried(points: Sequence[tuple[date, int]], on: date) -> int | None:
    """Amount of the newest point dated on or before `on`, None if there is none."""
    best: tuple[date, int] | None = None
    for point in points:
        if point[0] <= on and (best is None or point[0] >= best[0]):
            best = point
    return None if best is None else best[1]
