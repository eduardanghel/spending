"""Currency conversion on staging: the daily ECB fetch, and live rows converted from it.

Messages carry dates, currency codes, ids and counts only, never amounts or merchants.
"""

from datetime import timedelta

import pytest
from django.core.management import call_command
from django.db.backends.base.base import BaseDatabaseWrapper
from django.utils import timezone

from tests.acceptance.conftest import NO_BANKS, SyncRun, live_banksync_accounts

PUBLISHED_DAYS = 5
LOOKBACK_DAYS = 14  # enough to hold five ECB days across a long weekend
ECB_CURRENCIES = ("EUR", "RON", "USD", "CHF")
SETTLE_DAYS = 4  # newer rows may still be waiting for their rate to be published


def _run_daily() -> None:
    from ops.models import JobRun

    begun = timezone.now()
    try:
        call_command("daily", "--trigger", "acceptance", "--lock-wait", "600")
    finally:
        JobRun.objects.filter(trigger=JobRun.Trigger.ACCEPTANCE, started_at__gte=begun).delete()


def test_daily_fetches_ecb_rates(db_connection: BaseDatabaseWrapper) -> None:
    from django.conf import settings

    from connections.connectors.frankfurter import fetch_ecb_quotes, make_frankfurter_client
    from ledger.models import FxRate

    _run_daily()
    today = timezone.localdate()
    with make_frankfurter_client() as http:
        quotes = fetch_ecb_quotes(
            http, today - timedelta(days=LOOKBACK_DAYS), today - timedelta(days=1)
        )
    published = sorted({q.date for q in quotes})[-PUBLISHED_DAYS:]
    assert len(published) == PUBLISHED_DAYS, (
        f"only {len(published)} publication day(s) in the last {LOOKBACK_DAYS} days came back "
        f"from Frankfurter; expected at least {PUBLISHED_DAYS}"
    )
    reporting = settings.REPORTING_CURRENCY
    wanted = {(day, code) for day in published for code in ECB_CURRENCIES if code != reporting}
    have = set(
        FxRate.objects.filter(
            quote_currency=reporting, date__in=published, currency__in=ECB_CURRENCIES
        ).values_list("date", "currency")
    )
    missing = sorted(wanted - have)
    assert not missing, f"no {reporting} rate for {len(missing)} (day, currency) pair(s): {missing}"


def test_live_rows_converted(db_connection: BaseDatabaseWrapper, acceptance_sync: SyncRun) -> None:
    from django.conf import settings

    from ledger.models import FxRate, Transaction

    accounts = list(live_banksync_accounts())
    assert accounts, NO_BANKS
    _run_daily()  # so the rates exist, whatever order the tests ran in
    reporting = settings.REPORTING_CURRENCY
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
        booked_on__lt=cutoff,
        currency__in=convertible,
    )
    total = rows.count()
    if not total:
        pytest.skip(
            f"no booked live row older than {SETTLE_DAYS} days in {reporting} or an ECB "
            "currency, so there is nothing to check"
        )
    unconverted = rows.filter(amount_reporting__isnull=True)
    wrong = rows.exclude(reporting_currency=reporting)
    bad_ids = sorted(
        {*unconverted.values_list("id", flat=True), *wrong.values_list("id", flat=True)}
    )
    assert not bad_ids, (
        f"{len(bad_ids)} of {total} booked live row(s) older than {SETTLE_DAYS} days "
        f"aren't converted to {reporting} after sync {acceptance_sync.id}: ids {bad_ids[:50]}"
    )
