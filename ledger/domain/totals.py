"""Spend, income and moved totals (spec S4.8). Pure Python: no Django imports.

Spend is the negated sum of `spend`, `fee` and `refund` rows plus negative `interest`, so a
refund (positive) reduces it. Income is `income` rows plus positive `interest`. `moved`
keeps transfers, debt repayments and saving/investing apart, each signed, and never in
spend. A row with no amount in the reporting currency is counted in `unconverted` and
never treated as zero. Pending rows are only counted. A booked row with a blank kind is
not classified yet, so it is in no sum until the classifier gives it one.

`saved` is what went into savings and investing, net of what came back out (spec
"Investing and savings"). It reads one leg of each move, so a pair is never counted twice:
- a `saving_investing` row on any other account counts, negated (paying in is an outflow);
- a `transfer` or `debt_repayment` row on a savings, broker or pension account counts as
  it is. The flow stage gives both legs of a pair the kind of its inflow account, so money
  leaving savings for a current account or a card lands here, as a negative.
A `saving_investing` row on a savings, broker or pension account is never counted: it is
either the inflow leg of a pair already counted from the other side, or a move between two
savings accounts, which saves nothing.

An unpaired row on a savings, broker or pension account never changes `saved`. The flow
stage makes an outflow `spend` (flagged `transfer_unmatched` when the provider called it a
transfer) and an inflow `income`. Pairing it, or a rule of Eddie's that gives it a move
kind, turns it into a withdrawal or deposit (issue #336). The exception is an outflow
whose descriptor names one of Eddie's investing institutions: the flow stage makes it
`saving_investing`, so it is money moving between two wealth accounts and lands in
`moved` only, in neither spend nor saved (issue #342).
"""

from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field

from ledger.domain.accounts import AccountType, is_account_type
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
# Account types money is saved in. Matches the flow stage's investing accounts.
WEALTH_ACCOUNTS: frozenset[AccountType] = frozenset({"savings", "broker", "pension"})
_OUT_OF_WEALTH_KINDS = frozenset({TRANSFER, DEBT_REPAYMENT})


@dataclass(frozen=True, slots=True)
class TotalRow:
    amount_reporting: int | None
    reporting_currency: str | None
    amount: int
    flow_kind: str
    status: str
    needs_review: bool
    # Type of the row's own account, which `saved` depends on. Required and checked, so a
    # caller that forgets it or misspells it fails at construction instead of reading as
    # a spending account. Keyword-only, so the subclasses can add positional fields after it.
    account_type: AccountType = field(kw_only=True)

    def __post_init__(self) -> None:
        if not is_account_type(self.account_type):
            raise ValueError(f"unknown account type {self.account_type!r}")


@dataclass(frozen=True, slots=True)
class CategoryRow(TotalRow):
    category_id: int | None


@dataclass(frozen=True, slots=True)
class KeyedRow(TotalRow):
    """A row with its group (a folded merchant, a country) and the name to show it by."""

    key: str
    name: str


@dataclass(frozen=True, slots=True)
class SpendGroup:
    key: str
    name: str
    spend: int
    currency: str
    count: int  # rows that added to `spend`


@dataclass(frozen=True, slots=True)
class Totals:
    currency: str
    spend: int
    income: int
    moved: dict[str, int]
    unconverted: int
    pending_excluded: int
    needs_review: int
    saved: int  # net paid into savings and investing; see the module docstring


def _spend_value(row: TotalRow, currency: str) -> int | None:
    """What a row adds to spend (negated amount), or None if it adds nothing.

    The one place that decides which rows are spend, shared by `totals` and
    `spend_by_category` so the two cannot drift.
    """
    if row.status == PENDING:
        return None
    value = row.amount_reporting
    if value is None or row.reporting_currency != currency:
        return None
    kind = row.flow_kind
    if kind in _SPEND_KINDS or (kind == INTEREST and value < 0):
        return -value
    return None


def contributes_to_spend(row: TotalRow, currency: str) -> bool:
    """True if the row adds to spend, by the same rules as `totals`."""
    return _spend_value(row, currency) is not None


def _saved_value(kind: str, account_type: AccountType, value: int) -> int:
    if account_type in WEALTH_ACCOUNTS:
        return value if kind in _OUT_OF_WEALTH_KINDS else 0
    return -value if kind == SAVING_INVESTING else 0


def totals(rows: Iterable[TotalRow], *, currency: str) -> Totals:
    spend = income = unconverted = pending_excluded = needs_review = saved = 0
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
        spend_value = _spend_value(row, currency)
        if spend_value is not None:
            spend += spend_value
        elif kind in (INCOME, INTEREST):
            income += value
        elif kind in moved:
            moved[kind] += value
            saved += _saved_value(kind, row.account_type, value)
    return Totals(
        currency, spend, income, moved, unconverted, pending_excluded, needs_review, saved
    )


def spend_by_category(
    rows: Iterable[CategoryRow], *, parents: Mapping[int, int | None], currency: str
) -> dict[int | None, int]:
    """Spend per category, using the same row rules as `totals`.

    A child holds its own spend and also adds it to its parent. A category missing
    from `parents` counts as top-level, so no row drops out of the sum. `None` is
    uncategorised.
    """
    result: dict[int | None, int] = {}
    for row in rows:
        value = _spend_value(row, currency)
        if value is None:
            continue
        key = row.category_id
        result[key] = result.get(key, 0) + value
        parent = parents.get(key) if key is not None else None
        if parent is not None:
            result[parent] = result.get(parent, 0) + value
    return result


def spend_by_key(rows: Iterable[KeyedRow], *, currency: str) -> list[SpendGroup]:
    """Spend per group, using the same row rules as `totals`, so the groups always add up
    to its `spend`. A group netted below zero by a refund is kept for the same reason.

    Ranked by spend, largest first, then by key. The name is the spelling most of the
    group's spend rows use, ties going to the first alphabetically.
    """
    spend: dict[str, int] = {}
    names: dict[str, Counter[str]] = {}
    for row in rows:
        value = _spend_value(row, currency)
        if value is None:
            continue
        spend[row.key] = spend.get(row.key, 0) + value
        names.setdefault(row.key, Counter())[row.name] += 1
    groups = [
        SpendGroup(
            key=key,
            name=min(names[key].items(), key=lambda kv: (-kv[1], kv[0]))[0],
            spend=value,
            currency=currency,
            count=names[key].total(),
        )
        for key, value in spend.items()
    ]
    return sorted(groups, key=lambda g: (-g.spend, g.key))
