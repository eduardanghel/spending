"""reconcile() over live staging data.

Messages carry ids, counts and currency codes only, never amounts or merchants.
"""

from datetime import timedelta

import pytest
from django.db.backends.base.base import BaseDatabaseWrapper
from django.utils import timezone

from tests.acceptance.conftest import NO_BANKS, SyncRun, live_banksync_accounts
from tests.acceptance.test_fx import SETTLE_DAYS


def test_live_reconcile_last_month(
    db_connection: BaseDatabaseWrapper, acceptance_sync: SyncRun
) -> None:
    from django.conf import settings

    from ledger.models import FxRate, Transaction
    from ledger.selectors import reconcile

    accounts = list(live_banksync_accounts())
    assert accounts, NO_BANKS
    reporting = settings.REPORTING_CURRENCY
    first_of_this_month = timezone.localdate().replace(day=1)
    end = first_of_this_month - timedelta(days=1)
    start = end.replace(day=1)

    result = reconcile(start, end, connection_ids=sorted({a.connection_id for a in accounts}))
    assert result.overall.currency == reporting
    assert result.overall.spend == sum(a.totals.spend for a in result.accounts)
    assert result.overall.income == sum(a.totals.income for a in result.accounts)

    convertible = {
        reporting,
        *FxRate.objects.filter(quote_currency=reporting)
        .values_list("currency", flat=True)
        .distinct(),
    }
    cutoff = timezone.localdate() - timedelta(days=SETTLE_DAYS)
    rows = Transaction.objects.filter(
        account__in=accounts,
        status=Transaction.Status.BOOKED,
        booked_on__gte=start,
        booked_on__lte=end,
        booked_on__lt=cutoff,
        currency__in=convertible,
    )
    total = rows.count()
    if not total:
        pytest.skip(
            f"no booked live row from {start} to {end} older than {SETTLE_DAYS} days in "
            f"{reporting} or an ECB currency, so there is nothing to check"
        )
    bad_ids = sorted(
        {
            *rows.filter(amount_reporting__isnull=True).values_list("id", flat=True),
            *rows.exclude(reporting_currency=reporting).values_list("id", flat=True),
        }
    )
    assert not bad_ids, (
        f"{len(bad_ids)} of {total} booked live row(s) from {start} to {end} aren't converted "
        f"to {reporting} after sync {acceptance_sync.id}: ids {bad_ids[:50]}"
    )
