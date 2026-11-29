"""Read layer for insights. Models and domain only (architecture section 3)."""

from collections.abc import Collection
from datetime import date

from django.conf import settings

from connections.models import Account, BalanceSnapshot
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
