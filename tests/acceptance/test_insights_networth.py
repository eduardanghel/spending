"""Net worth over time is built from balance snapshots, checked on the deployed stack."""

import datetime as dt
import uuid

from django.db.backends.base.base import BaseDatabaseWrapper


def test_net_worth_on_staging(db_connection: BaseDatabaseWrapper) -> None:
    from django.conf import settings
    from django.utils import timezone

    from connections.models import Account, BalanceSnapshot, Connection, Institution
    from insights.models import ManualValuation
    from insights.selectors import net_worth
    from insights.stages import ValuationsStage
    from ledger.pipeline import StageContext
    from ledger.services.snapshots import write_snapshot

    currency = settings.REPORTING_CURRENCY
    tag = uuid.uuid4().hex[:12]
    # The valuations stage deletes snapshots of manual accounts that have no valuation, so
    # the current account and the card live on a file institution of their own.
    file_institution = Institution.objects.create(
        name=f"Acceptance Networth {tag}", country="", connector_type="file"
    )
    manual_institution = Institution.objects.create(
        name=f"Acceptance Networth {tag} pension", country="", connector_type="manual"
    )
    try:
        file_connection = Connection.objects.create(
            institution=file_institution, status=Connection.Status.ACTIVE
        )
        manual_connection = Connection.objects.create(
            institution=manual_institution, status=Connection.Status.ACTIVE
        )
        accounts = {
            kind: Account.objects.create(
                connection=connection,
                external_id=f"acceptance-networth-{kind}",
                name=f"Synthetic {kind}",
                type=kind,
                currency=currency,
            )
            for kind, connection in (
                ("current", file_connection),
                ("card", file_connection),
                ("pension", manual_connection),
            )
        }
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
        result = ValuationsStage().run(StageContext(connection_ids=(manual_connection.id,)))
        assert result.ok, f"the {result.name} stage failed"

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
    finally:
        BalanceSnapshot.objects.filter(
            account__connection__institution__in=[file_institution, manual_institution]
        ).delete()
        ManualValuation.objects.filter(account__connection__institution=manual_institution).delete()
        for institution in (file_institution, manual_institution):
            Account.objects.filter(connection__institution=institution).delete()
            Connection.objects.filter(institution=institution).delete()
            institution.delete()
