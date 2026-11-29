"""Manual valuations reach net worth as balance snapshots, checked on the deployed stack."""

import datetime as dt
import uuid

from django.db.backends.base.base import BaseDatabaseWrapper


def test_manual_valuation_on_staging(db_connection: BaseDatabaseWrapper) -> None:
    from django.conf import settings
    from django.utils import timezone

    from connections.models import Account, BalanceSnapshot, Connection, Institution
    from insights.models import ManualValuation
    from insights.services.valuations import queue_valuation_reminders
    from insights.stages import ValuationsStage
    from ledger.pipeline import StageContext
    from ledger.stages import FxStage
    from notify.models import Notification

    name = f"Acceptance Valuation {uuid.uuid4().hex[:12]}"
    institution = Institution.objects.create(name=name, country="", connector_type="manual")
    account: Account | None = None
    try:
        connection = Connection.objects.create(
            institution=institution, status=Connection.Status.ACTIVE
        )
        account = Account.objects.create(
            connection=connection,
            external_id="acceptance-valuation",
            name="Synthetic pension",
            type="pension",
            currency=settings.REPORTING_CURRENCY,
        )
        yesterday = timezone.localdate() - dt.timedelta(days=1)
        valuation = ManualValuation(
            account=account,
            as_of=yesterday,
            amount=1234567,
            currency=settings.REPORTING_CURRENCY,
        )
        valuation.full_clean()
        valuation.save()

        ctx = StageContext(connection_ids=(connection.id,))
        for stage in (ValuationsStage(), FxStage()):
            result = stage.run(ctx)
            assert result.ok, f"the {result.name} stage failed"

        snapshots = list(BalanceSnapshot.objects.filter(account=account))
        assert len(snapshots) == 1, f"expected one snapshot, found {len(snapshots)}"
        snapshot = snapshots[0]
        assert snapshot.as_of == yesterday
        assert snapshot.amount == 1234567
        assert snapshot.currency == settings.REPORTING_CURRENCY
        assert snapshot.reporting_currency == settings.REPORTING_CURRENCY
        assert snapshot.amount_reporting == snapshot.amount

        next_month = (timezone.localdate().replace(day=1) + dt.timedelta(days=32)).replace(
            day=settings.VALUATION_REMINDER_DAY
        )
        key = f"valuation_reminder:{account.id}:{next_month:%Y-%m}"
        first = queue_valuation_reminders(today=next_month, account_ids=[account.id])
        second = queue_valuation_reminders(today=next_month, account_ids=[account.id])
        assert (first, second) == (1, 0), f"reminders queued {first} then {second}"
        reminders = list(Notification.objects.filter(dedupe_key=key))
        assert len(reminders) == 1, f"expected one reminder for {key}, found {len(reminders)}"
        assert reminders[0].type == Notification.Type.PENSION_REMINDER
        assert (
            Notification.objects.filter(dedupe_key__startswith=f"valuation_reminder:{account.id}:")
            .exclude(dedupe_key=key)
            .count()
            == 0
        ), "a reminder was queued for another month"
    finally:
        if account is not None:
            Notification.objects.filter(
                dedupe_key__startswith=f"valuation_reminder:{account.id}:"
            ).delete()
        BalanceSnapshot.objects.filter(account__connection__institution=institution).delete()
        ManualValuation.objects.filter(account__connection__institution=institution).delete()
        Account.objects.filter(connection__institution=institution).delete()
        Connection.objects.filter(institution=institution).delete()
        institution.delete()
