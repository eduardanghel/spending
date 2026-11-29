"""Alerts the daily run queues for the owner: a promo rate about to end."""

import logging
from collections.abc import Collection
from datetime import date

from connections.models import Account
from insights.domain import debt
from insights.models import DebtTerms
from notify.models import Notification

log = logging.getLogger(__name__)


def queue_promo_warnings(today: date, *, account_ids: Collection[int] | None = None) -> int:
    """Queue one warning per live card or loan whose promo rate ends within 60 days.

    The dedupe key holds the promo end date, so asking again adds nothing, and moving the
    date later makes a fresh warning. The payload carries ids and days only. Returns how
    many are new."""
    rows = DebtTerms.objects.filter(
        account__is_active=True,
        account__type__in=[Account.Type.CARD, Account.Type.LOAN],
        promo_ends_on__isnull=False,
    ).order_by("account_id")
    if account_ids is not None:
        rows = rows.filter(account_id__in=account_ids)
    queued = 0
    for row in rows:
        terms = row.as_terms()
        if row.promo_ends_on is None or not debt.promo_warning(terms, today):
            continue
        _, created = Notification.objects.get_or_create(
            dedupe_key=f"promo:{row.account_id}:{row.promo_ends_on.isoformat()}",
            defaults={
                "type": Notification.Type.PROMO_ENDING,
                "payload": {
                    "account_id": row.account_id,
                    "promo_ends_on": row.promo_ends_on.isoformat(),
                    "days_left": (row.promo_ends_on - today).days,
                },
            },
        )
        queued += created
    log.info("promo warnings queued=%d", queued)
    return queued
