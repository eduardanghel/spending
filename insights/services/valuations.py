"""Manual valuations become balance snapshots, so net worth sees them like any balance."""

import logging
from collections.abc import Collection
from datetime import date

from django.conf import settings
from django.db import transaction

from connections.models import Account, BalanceSnapshot, Connection, ConnectorType
from insights.models import ManualValuation
from ledger.services.snapshots import write_snapshot
from notify.models import Notification

log = logging.getLogger(__name__)


def snapshot_valuations(account_ids: Collection[int] | None = None) -> dict[str, int]:
    """Make the snapshots of manual accounts match their valuations.

    Only accounts on a `manual` connection are touched, whatever ids are passed in.
    Provider and file accounts keep the snapshots their own readers wrote."""
    accounts = Account.objects.filter(connection__institution__connector_type=ConnectorType.MANUAL)
    if account_ids is not None:
        accounts = accounts.filter(pk__in=account_ids)
    written = removed = 0
    with transaction.atomic():
        for account in accounts.select_related("connection__institution"):
            valuations = list(ManualValuation.objects.filter(account=account))
            for v in valuations:
                write_snapshot(account, v.as_of, v.amount, v.currency)
            written += len(valuations)
            stale = BalanceSnapshot.objects.filter(account=account).exclude(
                as_of__in=[v.as_of for v in valuations]
            )
            removed += stale.delete()[0]
    log.info("valuation snapshots written=%d removed=%d", written, removed)
    return {"snapshots": written, "removed": removed}


def queue_valuation_reminders(*, today: date, account_ids: Collection[int] | None = None) -> int:
    """Queue a reminder for each live manual account with no valuation this month.

    Nothing is queued before `VALUATION_REMINDER_DAY`. The dedupe key holds the month, so
    asking again, or on a later day, adds nothing. The payload carries ids only. Returns
    how many reminders are new."""
    if today.day < settings.VALUATION_REMINDER_DAY:
        return 0
    accounts = Account.objects.filter(
        is_active=True, connection__institution__connector_type=ConnectorType.MANUAL
    ).exclude(connection__status=Connection.Status.REVOKED)
    if account_ids is not None:
        accounts = accounts.filter(pk__in=account_ids)
    valued = ManualValuation.objects.filter(
        as_of__year=today.year, as_of__month=today.month
    ).values("account_id")
    month = f"{today:%Y-%m}"
    queued = 0
    for account_id in accounts.exclude(pk__in=valued).values_list("pk", flat=True):
        _, created = Notification.objects.get_or_create(
            dedupe_key=f"valuation_reminder:{account_id}:{month}",
            defaults={
                "type": Notification.Type.PENSION_REMINDER,
                "payload": {"account_id": account_id, "month": month},
            },
        )
        queued += created
    log.info("valuation reminders queued=%d", queued)
    return queued
