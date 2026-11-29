"""Budget lines: a category's limit for a month against what it spent. Pure Python."""

from collections.abc import Mapping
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
