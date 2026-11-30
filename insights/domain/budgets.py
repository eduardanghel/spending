"""Budget lines: a category's limit for a month against what it spent. Pure Python."""

from collections.abc import Collection, Mapping
from dataclasses import dataclass
from typing import Literal


@dataclass(frozen=True, slots=True)
class BudgetLine:
    category_id: int
    limit: int
    currency: str
    spent: int
    percent: int | None
    status: Literal["ok", "currency_mismatch"]


def percent(spent: int, limit: int) -> int | None:
    """Whole percent of the limit spent, rounded down so 79.9% never reads as 80.

    None when the limit is 0, because there is nothing to divide by. Integer maths only.
    """
    if limit == 0:
        return None
    return max(0, spent * 100 // limit)


def budget_lines(
    limits: Mapping[int, tuple[int, str]], spend: Mapping[int | None, int], currency: str
) -> list[BudgetLine]:
    """One line per limit, ordered by category id.

    A budget in another currency can't be compared with spend, so it gets no percent.
    """
    lines: list[BudgetLine] = []
    for category_id in sorted(limits):
        limit, limit_currency = limits[category_id]
        spent = spend.get(category_id, 0)
        if limit_currency != currency:
            lines.append(
                BudgetLine(category_id, limit, limit_currency, spent, None, "currency_mismatch")
            )
        else:
            lines.append(
                BudgetLine(category_id, limit, limit_currency, spent, percent(spent, limit), "ok")
            )
    return lines


def unbudgeted_spend(
    spend: Mapping[int | None, int],
    parents: Mapping[int, int | None],
    budgeted: Collection[int],
) -> dict[int, int]:
    """Spend of each unbudgeted top-level category that no budget line already shows.

    `spend` is the rollup, so a parent holds its children's spend. A budgeted child has its
    own line, so its spend comes off the parent's, or the money would show twice. That
    includes a child netted below zero by a refund: the parent's rollup is lower by the same
    amount. A parent left with nothing above 0 gets no line.

    Categories are at most two levels deep (a database trigger enforces it), so the
    children are all there is below a parent.
    """
    remainder = {
        cid: value
        for cid, value in spend.items()
        if cid is not None and parents.get(cid) is None and cid not in budgeted
    }
    for cid in budgeted:
        parent = parents.get(cid)
        if parent in remainder:
            remainder[parent] -= spend.get(cid, 0)
    return {cid: value for cid, value in remainder.items() if value > 0}
