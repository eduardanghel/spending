"""Read layer for insights. Models and domain only (architecture section 3)."""

from collections.abc import Collection
from dataclasses import dataclass
from datetime import date

from django.conf import settings

from connections.models import Account, BalanceSnapshot
from insights.domain import debt
from insights.domain.debt import Projection, Terms
from insights.domain.networth import GROUP_OF, AccountMeta, NetWorthDay, SnapshotPoint, series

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
