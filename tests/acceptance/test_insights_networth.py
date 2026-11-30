"""Net worth over time is built from balance snapshots, checked on the deployed stack."""

import datetime as dt

from django.db.backends.base.base import BaseDatabaseWrapper

from tests.acceptance.insights_data import run_stages, synthetic_account


def test_net_worth_on_staging(db_connection: BaseDatabaseWrapper) -> None:
    from django.conf import settings
    from django.utils import timezone

    from insights.models import ManualValuation
    from insights.selectors import net_worth
    from insights.stages import ValuationsStage
    from ledger.services.snapshots import write_snapshot

    currency = settings.REPORTING_CURRENCY
    # The valuations stage deletes snapshots of manual accounts that have no valuation, so
    # the current account and the card live on file institutions of their own.
    with (
        synthetic_account("Networth", kind="current", connector_type="file") as current,
        synthetic_account("Networth", kind="card", connector_type="file") as card,
        synthetic_account("Networth pension", kind="pension", connector_type="manual") as pension,
    ):
        accounts = {"current": current, "card": card, "pension": pension}
        today = timezone.localdate()
        write_snapshot(accounts["current"], today - dt.timedelta(days=5), 100000, currency)
        write_snapshot(accounts["card"], today - dt.timedelta(days=3), 20000, currency)
        valuation = ManualValuation(
            account=accounts["pension"],
            as_of=today - dt.timedelta(days=4),
            amount=500000,
            currency=currency,
        )
        valuation.full_clean()
        valuation.save()
        run_stages(pension.connection_id, ValuationsStage())

        days = net_worth(
            today - dt.timedelta(days=5),
            today,
            account_ids=[a.id for a in accounts.values()],
        )
        assert [d.day for d in days] == [today - dt.timedelta(days=n) for n in range(5, -1, -1)]
        totals = [d.total for d in days]
        assert totals == [100000, 600000, 580000, 580000, 580000, 580000], (
            f"net worth per day was {totals}"
        )
        for d in days:
            assert sum(d.by_group.values()) == d.total, f"groups do not add up on {d.day}"
