"""Device registration and push delivery state. Never log a token, a title or a body."""

import logging
from collections.abc import Collection
from datetime import datetime, timedelta
from typing import Any

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q, QuerySet
from django.utils import timezone

from notify.models import Device, Notification

logger = logging.getLogger(__name__)

_HEX = set("0123456789abcdef")


def register_device(
    token: str, environment: str = Device.Environment.PRODUCTION
) -> tuple[Device, bool]:
    """Store the token (lowercased), mark it active and set its APNs environment.

    Returns the device and whether it is new.
    """
    token = token.strip().lower()
    if not 64 <= len(token) <= 200 or not set(token) <= _HEX:
        raise ValidationError({"apns_token": "Must be 64 to 200 hex characters."})
    device, created = Device.objects.get_or_create(
        apns_token=token, defaults={"environment": environment}
    )
    if not created:
        device.is_active = True
        device.environment = environment
        device.save(update_fields=["is_active", "environment", "last_seen_at"])
    return device, created


# --- delivery state (spec M5 section 4.3) ---------------------------------------------
#
# A row goes pending -> sending -> sent, failed or skipped. `claim_pending` commits the
# `sending` mark before any network call, and each outcome is written in its own short
# transaction, so a crash loses at most the row in flight. That row stays `sending` and
# a later claim marks it failed/unknown: it may already have gone out, so it never goes again.

STALE_AFTER = timedelta(hours=48)
STUCK_AFTER = timedelta(minutes=10)
# How long one delivery run may spend sending, counted from its claim. It sits well inside
# STUCK_AFTER, so a run slowed by APNs timeouts puts its unsent rows back before the next
# run would find them still `sending` and fail them as unknown.
RUN_BUDGET = timedelta(minutes=8)
MAX_ATTEMPTS = 5
_THRESHOLD_SUPERSEDED = 80
_THRESHOLD_SUPERSEDING = 100

Status = Notification.Status


def _scoped(notification_ids: Collection[int] | None) -> QuerySet[Notification]:
    rows = Notification.objects.all()
    if notification_ids is not None:
        rows = rows.filter(pk__in=notification_ids)
    return rows


def _locked_ids(rows: QuerySet[Notification]) -> list[int]:
    return list(rows.select_for_update(skip_locked=True).values_list("pk", flat=True))


def _lock_due(rows: QuerySet[Notification], now: datetime, limit: int) -> list[Notification]:
    """Pending rows that are due, oldest first, locked so no other claim can take them."""
    due = (
        rows.filter(status=Status.PENDING)
        .filter(Q(send_after__isnull=True) | Q(send_after__lte=now))
        .order_by("created_at", "pk")
        .select_for_update(skip_locked=True)
    )
    return list(due[:limit])


def _superseded(claimed: list[Notification]) -> set[int]:
    """80% budget rows whose 100% for the same category and month is in the same claim."""

    def key(n: Notification) -> tuple[object, object]:
        return n.payload.get("category_id"), n.payload.get("month")

    budgets = [n for n in claimed if n.type == Notification.Type.BUDGET_THRESHOLD]
    full = {key(n) for n in budgets if n.payload.get("threshold") == _THRESHOLD_SUPERSEDING}
    return {
        n.pk
        for n in budgets
        if n.payload.get("threshold") == _THRESHOLD_SUPERSEDED and key(n) in full
    }


def _give_up(ids: Collection[int], code: str, now: datetime) -> None:
    """Send these rows to no more devices. One a phone already has is recorded as sent,
    keeping `code` so we can tell the devices it never reached were given up on. The
    rest are skipped. Either way no device gets it again."""
    rows = Notification.objects.filter(pk__in=ids)
    rows.exclude(sent_to=[]).update(status=Status.SENT, sent_at=now, last_error=code)
    rows.filter(sent_to=[]).update(status=Status.SKIPPED, last_error=code)


def claim_pending(
    now: datetime, limit: int = 200, *, notification_ids: Collection[int] | None = None
) -> list[Notification]:
    """Claim due pending rows for one delivery run and commit before anything is sent.

    First, rows pending for over 48 hours become skipped/stale, and rows another run left
    in `sending` over 10 minutes ago become failed/unknown. Then up to `limit` due rows are
    taken oldest first with SKIP LOCKED, so concurrent runs never share a row. In that
    claim, an 80% budget row whose 100% is also claimed is skipped/superseded. A stale or
    superseded row that already reached a phone (`sent_to`) becomes sent instead, with
    the same code, and goes to no more devices.

    Returns the claimed rows in order: the ones to send are `sending`, the superseded ones
    come back already `skipped` or `sent` so the caller can count them. With `notification_ids`,
    every step touches only those rows.
    """
    rows = _scoped(notification_ids)
    with transaction.atomic():
        stale = _locked_ids(rows.filter(status=Status.PENDING, created_at__lt=now - STALE_AFTER))
        _give_up(stale, "stale", now)
        stuck = _locked_ids(rows.filter(status=Status.SENDING, claimed_at__lt=now - STUCK_AFTER))
        Notification.objects.filter(pk__in=stuck).update(status=Status.FAILED, last_error="unknown")

        claimed = _lock_due(rows, now, limit)
        superseded = _superseded(claimed)
        _give_up(superseded, "superseded", now)
        sending = [n.pk for n in claimed if n.pk not in superseded]
        Notification.objects.filter(pk__in=sending).update(status=Status.SENDING, claimed_at=now)
    for n in claimed:
        if n.pk in superseded:
            # A row some phone already showed went out, so it is sent, not skipped.
            n.status = Status.SENT if n.sent_to else Status.SKIPPED
            n.last_error = "superseded"
            n.sent_at = now if n.sent_to else n.sent_at
        else:
            n.status, n.claimed_at = Status.SENDING, now
    if stale or stuck or claimed:
        logger.info(
            "push claim stale=%d stuck=%d claimed=%d superseded=%d",
            len(stale),
            len(stuck),
            len(claimed),
            len(superseded),
        )
    return claimed


def _finish(n: Notification, *, from_statuses: Collection[str], **fields: Any) -> bool:
    """Write one outcome in its own transaction, only while the row is still ours.

    A row a later run already marked failed/unknown is left alone: it may have gone out."""
    with transaction.atomic():
        done = Notification.objects.filter(pk=n.pk, status__in=from_statuses).update(**fields) == 1
    if done:
        for name, value in fields.items():
            setattr(n, name, value)
    return done


def mark_sent(n: Notification, *, now: datetime | None = None) -> bool:
    """Each mark returns whether it recorded anything: False when the row wasn't ours."""
    # A row a slow run lost to failed/unknown did go out after all, so record that.
    return _finish(
        n,
        from_statuses=(Status.SENDING, Status.FAILED),
        status=Status.SENT,
        sent_at=now or timezone.now(),
        last_error="",
    )


def mark_retry(n: Notification, code: str) -> str | None:
    """Count an attempt and put the row back, or fail it at the fifth.

    Returns the new status, or None when the row was no longer ours to change."""
    with transaction.atomic():
        row = (
            Notification.objects.select_for_update().filter(pk=n.pk, status=Status.SENDING).first()
        )
        if row is None:
            return None
        attempts = row.attempts + 1
        failed = attempts >= MAX_ATTEMPTS
        status = Status.FAILED if failed else Status.PENDING
        Notification.objects.filter(pk=n.pk).update(
            status=status, attempts=attempts, last_error=code[:40]
        )
    n.status, n.attempts, n.last_error = status, attempts, code[:40]
    return status


def mark_config_error(n: Notification, code: str) -> bool:
    """Put the row back without costing an attempt: the fault is ours, not the row's."""
    return _finish(n, from_statuses=(Status.SENDING,), status=Status.PENDING, last_error=code[:40])


def mark_partly_sent(n: Notification, sent_to: Collection[int], code: str) -> bool:
    """Put back a row some devices already have, recording which, without costing an
    attempt. The next run sends it only to the devices not in `sent_to`."""
    return _finish(
        n,
        from_statuses=(Status.SENDING,),
        status=Status.PENDING,
        sent_to=sorted(sent_to),
        last_error=code[:40],
    )


def mark_skipped(n: Notification, code: str) -> bool:
    return _finish(n, from_statuses=(Status.SENDING,), status=Status.SKIPPED, last_error=code[:40])


def mark_failed(n: Notification, code: str) -> bool:
    return _finish(n, from_statuses=(Status.SENDING,), status=Status.FAILED, last_error=code[:40])


def deactivate_device(device: Device) -> None:
    Device.objects.filter(pk=device.pk).update(is_active=False)
    device.is_active = False
