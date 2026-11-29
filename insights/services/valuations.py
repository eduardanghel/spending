"""Manual valuations become balance snapshots, so net worth sees them like any balance."""

import logging
from collections.abc import Collection

from django.db import transaction

from connections.models import Account, BalanceSnapshot, ConnectorType
from insights.models import ManualValuation
from ledger.services.snapshots import write_snapshot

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
