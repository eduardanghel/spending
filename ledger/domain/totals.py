"""Spend, income and moved totals (spec S4.8). Pure Python: no Django imports.

Spend is the negated sum of `spend`, `fee` and `refund` rows plus negative `interest`, so a
refund (positive) reduces it. Income is `income` rows plus positive `interest`. `moved`
keeps transfers, debt repayments and saving/investing apart, each signed, and never in
spend. A row with no amount in the reporting currency is counted in `unconverted` and
never treated as zero. Pending rows are only counted. A booked row with a blank kind is
not classified yet, so it is in no sum until the classifier gives it one.
"""

from collections.abc import Iterable
from dataclasses import dataclass

from ledger.domain.flow import (
    DEBT_REPAYMENT,
    FEE,
    INCOME,
    INTEREST,
    REFUND,
    SAVING_INVESTING,
    SPEND,
    TRANSFER,
)

PENDING = "pending"
BOOKED = "booked"
MOVED_KINDS = (TRANSFER, DEBT_REPAYMENT, SAVING_INVESTING)
_SPEND_KINDS = frozenset({SPEND, FEE, REFUND})


@dataclass(frozen=True, slots=True)
class TotalRow:
    amount_reporting: int | None
    reporting_currency: str | None
    amount: int
    flow_kind: str
    status: str
    needs_review: bool


@dataclass(frozen=True, slots=True)
class Totals:
    currency: str
    spend: int
    income: int
    moved: dict[str, int]
    unconverted: int
    pending_excluded: int
    needs_review: int


def totals(rows: Iterable[TotalRow], *, currency: str) -> Totals:
    spend = income = unconverted = pending_excluded = needs_review = 0
    moved = dict.fromkeys(MOVED_KINDS, 0)
    for row in rows:
        if row.status == PENDING:
            pending_excluded += 1
            continue
        if row.needs_review:
            needs_review += 1
        value = row.amount_reporting
        if value is None or row.reporting_currency != currency:
            unconverted += 1
            continue
        kind = row.flow_kind
        if kind in _SPEND_KINDS or (kind == INTEREST and value < 0):
            spend -= value
        elif kind in (INCOME, INTEREST):
            income += value
        elif kind in moved:
            moved[kind] += value
    return Totals(currency, spend, income, moved, unconverted, pending_excluded, needs_review)
