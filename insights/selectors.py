"""Read layer for insights. Models and domain only (architecture section 3)."""

from calendar import monthrange
from collections.abc import Collection
from dataclasses import dataclass
from datetime import date, timedelta

from django.conf import settings
from django.db.models import Max

from connections.models import Account, BalanceSnapshot
from insights.domain import debt
from insights.domain.budgets import BudgetLine, budget_lines
from insights.domain.debt import Projection, Terms
from insights.domain.networth import GROUP_OF, AccountMeta, NetWorthDay, SnapshotPoint, series
from insights.models import Budget
from ledger.domain.totals import (
    CategoryRow,
    Totals,
    contributes_to_spend,
    spend_by_category,
    totals,
)
from ledger.models import Category, Transaction

# Days back from today; None means from the earliest snapshot.
RANGES: dict[str, int | None] = {"1m": 30, "3m": 91, "1y": 365, "all": None}


def net_worth(
    start: date, end: date, *, account_ids: Collection[int] | None = None
) -> list[NetWorthDay]:
    """Daily net worth from `start` to `end`, optionally for some accounts only.

    Snapshots from before `start` are loaded too, because they carry forward into it, and
    so are ones after `end`: an inactive account counts up to its last snapshot overall.
    """
    accounts = Account.objects.select_related("connection__institution")
    if account_ids is not None:
        accounts = accounts.filter(id__in=account_ids)
    metas = [
        AccountMeta(
            account_id=a.id,
            group=GROUP_OF[a.type],
            country=a.connection.institution.country,
            is_active=a.is_active,
        )
        for a in accounts
    ]
    rows = BalanceSnapshot.objects.filter(account_id__in=[m.account_id for m in metas]).values_list(
        "account_id", "as_of", "amount_reporting", "reporting_currency"
    )
    points = [SnapshotPoint(*row) for row in rows]
    return series(points, metas, start=start, end=end, currency=settings.REPORTING_CURRENCY)


@dataclass(frozen=True, slots=True)
class DebtLine:
    account_id: int
    name: str
    currency: str
    owed: int
    terms: Terms | None
    monthly_payment: int | None
    projection: Projection | None
    promo_warning: bool


def debts(today: date, *, account_ids: Collection[int] | None = None) -> list[DebtLine]:
    """Active cards and loans with a balance, with payoff projections where terms are known.

    Amounts are in each account's own currency. The monthly payment is the average paydown
    over the last three complete months, or the minimum payment when there is no history.
    """
    accounts = Account.objects.filter(
        is_active=True, type__in=[Account.Type.CARD, Account.Type.LOAN]
    ).select_related("debt_terms")
    if account_ids is not None:
        accounts = accounts.filter(id__in=account_ids)
    accounts = accounts.order_by("name", "id")
    by_account: dict[int, list[tuple[date, int]]] = {}
    for account_id, as_of, amount in BalanceSnapshot.objects.filter(
        account_id__in=accounts.values("id"), as_of__lte=today
    ).values_list("account_id", "as_of", "amount"):
        by_account.setdefault(account_id, []).append((as_of, amount))
    ends = debt.month_ends(today)
    lines: list[DebtLine] = []
    for account in accounts:
        points = by_account.get(account.id)
        latest = debt.carried(points, today) if points else None
        if latest is None:
            continue
        owed = -latest
        month_end_owed = [-c for e in ends if (c := debt.carried(points or [], e)) is not None]
        row = getattr(account, "debt_terms", None)
        terms = row.as_terms() if row else None
        payment = debt.repayment(month_end_owed, terms.min_payment if terms else None)
        lines.append(
            DebtLine(
                account_id=account.id,
                name=account.name,
                currency=account.currency,
                owed=owed,
                terms=terms,
                monthly_payment=payment,
                projection=debt.project(owed, terms, payment, today=today) if terms else None,
                promo_warning=terms is not None and debt.promo_warning(terms, today),
            )
        )
    return lines


TOP_CATEGORY_COUNT = 5


@dataclass(frozen=True, slots=True)
class MonthSummary:
    month: date
    currency: str
    totals: Totals
    previous_spend_to_date: int
    by_category: dict[int | None, int]
    top_categories: list[tuple[int | None, int]]
    budgets: list[BudgetLine]
    uncategorised: int


def budget_limits(month: date) -> dict[int, tuple[int, str]]:
    """`month` must be the 1st. Its own budgets, else the newest earlier month's (not copied)."""
    own = Budget.objects.filter(month=month)
    if not own.exists():
        latest = Budget.objects.filter(month__lt=month).aggregate(m=Max("month"))["m"]
        if latest is None:
            return {}
        own = Budget.objects.filter(month=latest)
    return {
        cid: (limit, cur) for cid, limit, cur in own.values_list("category_id", "limit", "currency")
    }


def _category_rows(start: date, end: date) -> list[CategoryRow]:
    values = Transaction.objects.filter(booked_on__gte=start, booked_on__lte=end).values_list(
        "amount_reporting",
        "reporting_currency",
        "amount",
        "flow_kind",
        "status",
        "needs_review",
        "category_id",
    )
    return [CategoryRow(*v) for v in values]


def totals_between(start: date, end: date) -> Totals:
    """Totals over booked and pending rows from `start` to `end`, both included."""
    return totals(_category_rows(start, end), currency=settings.REPORTING_CURRENCY)


def month_summary(month: date, *, today: date) -> MonthSummary:
    """Spend, income and budgets from the 1st of `month` up to today (or its last day)."""
    currency = settings.REPORTING_CURRENCY
    end = min(today, month.replace(day=monthrange(month.year, month.month)[1]))
    rows = _category_rows(month, end)

    prev_last = month - timedelta(days=1)
    prev_start = prev_last.replace(day=1)
    prev_end = prev_start.replace(day=min(end.day, prev_last.day))
    previous = totals_between(prev_start, prev_end)

    parents = dict(Category.objects.values_list("id", "parent_id"))
    by_category = spend_by_category(rows, parents=parents, currency=currency)
    ranked = sorted(
        (
            (key, value)
            for key, value in by_category.items()
            if value > 0 and (key is None or parents.get(key) is None)
        ),
        key=lambda kv: (-kv[1], kv[0] is None, kv[0] or 0),
    )
    uncategorised = sum(
        1 for r in rows if r.category_id is None and contributes_to_spend(r, currency)
    )
    return MonthSummary(
        month=month,
        currency=currency,
        totals=totals(rows, currency=currency),
        previous_spend_to_date=previous.spend,
        by_category=by_category,
        top_categories=ranked[:TOP_CATEGORY_COUNT],
        budgets=budget_lines(budget_limits(month), by_category, currency),
        uncategorised=uncategorised,
    )
