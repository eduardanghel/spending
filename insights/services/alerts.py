"""Alerts the daily and sync runs queue: budget thresholds, large new transactions (spec S4.8)
and a promo rate about to end (spec S4.10)."""

import logging
from collections.abc import Collection
from datetime import date, datetime, timedelta

from django.conf import settings
from django.db import transaction
from django.db.models.functions import Abs
from django.utils import timezone

from connections.models import Account
from insights.domain import debt
from insights.models import DebtTerms
from insights.selectors import month_summary, totals_between
from ledger.models import FlowKind, Transaction
from ledger.pipeline import StageContext
from notify.models import Notification

log = logging.getLogger(__name__)

BUDGET_THRESHOLDS = (80, 100)
LARGE_KINDS = (FlowKind.SPEND, FlowKind.FEE, FlowKind.REFUND)
FRESH_FOR = timedelta(hours=24)
BOOKED_WITHIN = timedelta(days=7)
# Promo warnings are for these accounts only, at queue time and again at send time.
PROMO_ACCOUNT_TYPES = (Account.Type.CARD, Account.Type.LOAN)
# Skip codes the push run gives a promo row whose account or terms no longer match it.
# Each can be undone by an edit, so the row is queued again when the terms match.
PROMO_STALE_CODES = ("promo_changed", "promo_unknown", "account_gone")


def queue_alerts(ctx: StageContext, *, now: datetime) -> dict[str, int]:
    """Queue budget-threshold and large-transaction notifications. Returns the new ones.

    Budgets cover every account, so they ignore the connection scope. Large-transaction
    alerts only look at rows created in the last 24 hours and booked in the last 7 days, so a
    backfill or an old statement queues nothing. Payloads carry ids and figures, no merchant."""
    today = timezone.localdate(now)
    month_start = today.replace(day=1)
    month = f"{month_start:%Y-%m}"
    counts = {"budget_80": 0, "budget_100": 0, "large": 0}
    with transaction.atomic():
        for line in month_summary(month_start, today=today).budgets:
            if line.status != "ok" or line.percent is None:
                continue
            for threshold in BUDGET_THRESHOLDS:
                if line.percent < threshold:
                    continue
                _, created = Notification.objects.get_or_create(
                    dedupe_key=f"budget:{line.category_id}:{month}:{threshold}",
                    defaults={
                        "type": Notification.Type.BUDGET_THRESHOLD,
                        "payload": {
                            "category_id": line.category_id,
                            "month": month,
                            "threshold": threshold,
                            "spent": line.spent,
                            "limit": line.limit,
                            "currency": line.currency,
                        },
                    },
                )
                counts[f"budget_{threshold}"] += created

        recent = (
            Transaction.objects.filter(
                status=Transaction.Status.BOOKED,
                flow_kind__in=LARGE_KINDS,
                reporting_currency=settings.REPORTING_CURRENCY,
                created_at__gte=now - FRESH_FOR,
                booked_on__gte=today - BOOKED_WITHIN,
                booked_on__lte=today,
            )
            .alias(size=Abs("amount_reporting"))
            .filter(size__gte=settings.LARGE_TRANSACTION_MINOR)
        )
        if ctx.connection_ids:
            recent = recent.filter(account__connection_id__in=ctx.connection_ids)
        for txn_id in recent.values_list("pk", flat=True):
            _, created = Notification.objects.get_or_create(
                dedupe_key=f"large_txn:{txn_id}",
                defaults={
                    "type": Notification.Type.LARGE_TRANSACTION,
                    "payload": {"transaction_id": txn_id},
                },
            )
            counts["large"] += created
    log.info("alerts queued %s", counts)
    return counts


def queue_promo_warnings(today: date, *, account_ids: Collection[int] | None = None) -> int:
    """Queue one warning per live card or loan whose promo rate ends within 60 days.

    The dedupe key holds the promo end date, so asking again adds nothing, and moving the
    date later makes a fresh warning. A warning the push run skipped because the terms had
    changed is queued again once they match it. The payload carries ids and days only.
    Returns how many are new or queued again."""
    rows = DebtTerms.objects.filter(
        account__is_active=True,
        account__type__in=PROMO_ACCOUNT_TYPES,
        promo_ends_on__isnull=False,
        # Without a rate the push run can only skip it, so don't queue it or queue it again.
        promo_apr__isnull=False,
    ).order_by("account_id")
    if account_ids is not None:
        rows = rows.filter(account_id__in=account_ids)
    queued = 0
    for row in rows:
        terms = row.as_terms()
        if row.promo_ends_on is None or not debt.promo_warning(terms, today):
            continue
        payload = {
            "account_id": row.account_id,
            "promo_ends_on": row.promo_ends_on.isoformat(),
            "days_left": (row.promo_ends_on - today).days,
        }
        note, created = Notification.objects.get_or_create(
            dedupe_key=f"promo:{row.account_id}:{row.promo_ends_on.isoformat()}",
            defaults={"type": Notification.Type.PROMO_ENDING, "payload": payload},
        )
        queued += created or _requeue(note, payload)
    log.info("promo warnings queued=%d", queued)
    return queued


def _requeue(note: Notification, payload: dict[str, object]) -> bool:
    """Put a promo row skipped as out of date back to pending, as if newly queued.

    The terms match it again, so without this a date moved and then moved back would
    never be warned about. Only rows skipped for those codes are touched, in one
    conditional update, so a row that went out, failed or is in flight stays as it is.
    `created_at` is reset or the next claim would age the row out as stale."""
    return (
        Notification.objects.filter(
            pk=note.pk, status=Notification.Status.SKIPPED, last_error__in=PROMO_STALE_CODES
        ).update(
            status=Notification.Status.PENDING,
            last_error="",
            attempts=0,
            claimed_at=None,
            created_at=timezone.now(),
            payload=payload,
        )
        == 1
    )


def queue_digests(today: date) -> dict[str, int]:
    """Queue the weekly digest (Sundays) and the month-end recap (the 1st), once each.

    `today` is the local date. A Sunday that was missed is skipped, never sent on Monday.
    Payloads hold totals and ids only: no merchant, description or category name."""
    counts = {"weekly": 0, "month_end": 0}
    with transaction.atomic():
        if today.isoweekday() == 7:
            iso = today.isocalendar()
            week = f"{iso.year}-W{iso.week:02d}"
            start = today - timedelta(days=6)
            t = totals_between(start, today)
            _, created = Notification.objects.get_or_create(
                dedupe_key=f"weekly:{week}",
                defaults={
                    "type": Notification.Type.WEEKLY_DIGEST,
                    "payload": {
                        "week": week,
                        "start": start.isoformat(),
                        "end": today.isoformat(),
                        "currency": t.currency,
                        "spend": t.spend,
                        "income": t.income,
                        "moved": dict(t.moved),
                        "unconverted": t.unconverted,
                    },
                },
            )
            counts["weekly"] += created
        if today.day == 1:
            first = (today - timedelta(days=1)).replace(day=1)
            month = f"{first:%Y-%m}"
            summary = month_summary(first, today=today)
            _, created = Notification.objects.get_or_create(
                dedupe_key=f"month_end:{month}",
                defaults={
                    "type": Notification.Type.MONTH_END,
                    "payload": {
                        "month": month,
                        "currency": summary.currency,
                        "spend": summary.totals.spend,
                        "income": summary.totals.income,
                        "moved": dict(summary.totals.moved),
                        "saved": summary.totals.saved,
                        "unconverted": summary.totals.unconverted,
                        "previous_spend_to_date": summary.previous_spend_to_date,
                        "uncategorised": summary.uncategorised,
                        "top_categories": [[cid, spend] for cid, spend in summary.top_categories],
                        "budgets": [
                            {
                                "category_id": b.category_id,
                                "limit": b.limit,
                                "currency": b.currency,
                                "spent": b.spent,
                                "percent": b.percent,
                                "status": b.status,
                            }
                            for b in summary.budgets
                        ],
                    },
                },
            )
            counts["month_end"] += created
    log.info("digests queued %s", counts)
    return counts
