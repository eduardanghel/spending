"""Runs a job's stages and records the outcome as a JobRun, and starts a sync on request."""

import datetime as dt
import logging
import math
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from zoneinfo import ZoneInfo

from django.conf import settings
from django.db import connection, transaction
from django.utils import timezone

from ledger.pipeline import Stage, StageContext, StageFailed, StageResult, run_stages
from ops.models import JobRun, SyncRequest
from ops.runjobs import RunApiError
from spending.locks import job_lock

logger = logging.getLogger(__name__)


def _entry(result: StageResult) -> dict[str, object]:
    return {
        "name": result.name,
        "ok": result.ok,
        "counts": {str(k): int(v) for k, v in result.counts.items()},
    }


def run_job(
    name: str,
    stages: Sequence[Stage],
    ctx: StageContext,
    trigger: str,
    *,
    lock_wait: float = 0,
) -> JobRun:
    with job_lock(name, wait_seconds=lock_wait) as got:
        if not got:
            logger.warning("%s skipped: another run holds the lock", name)
            return JobRun.objects.create(
                name=name,
                trigger=trigger,
                status=JobRun.Status.SKIPPED,
                finished_at=timezone.now(),
                stages=[],
            )
        return _run_locked(name, stages, ctx, trigger)


def _run_locked(name: str, stages: Sequence[Stage], ctx: StageContext, trigger: str) -> JobRun:
    run = JobRun.objects.create(name=name, trigger=trigger)
    entries: list[dict[str, object]] = []
    status = JobRun.Status.OK
    try:
        results = run_stages(stages, ctx)
        entries = [_entry(r) for r in results]
        if not all(r.ok for r in results):
            status = JobRun.Status.FAILED
    except StageFailed as exc:
        logger.error("job %s failed at stage %s", name, exc.stage, exc_info=True)
        entries = [_entry(r) for r in exc.results]
        entries.append({"name": exc.stage, "ok": False, "counts": {}})
        status = JobRun.Status.FAILED
    with transaction.atomic():
        run.stages = entries
        run.status = status
        run.finished_at = timezone.now()
        run.save(update_fields=["stages", "status", "finished_at"])
    return run


# POST /sync limits (spec 4.12): at most one sync an hour, 4 on-demand runs a day on top of
# the 4 scheduled ones, and 8 runs a day in all.
SYNC_GAP = dt.timedelta(minutes=60)
ON_DEMAND_PER_DAY = 4
RUNS_PER_DAY = 8
# A `pending` SyncRequest older than this is one whose API call died before the Run API
# answered, so it counts as failed. The call takes seconds: the Run API request has a 10 s
# httpx timeout and the token refresh its own, so a live call is never this old. If one
# were, its late save sets the row back to `started`, which is the truth.
PENDING_CUTOFF = dt.timedelta(minutes=10)
# Fixed key for pg_advisory_xact_lock. job_lock's keys come from hashtext(), which is a
# 32-bit int, so a key above 2**31 can't collide with them. The import lock's keys are
# 64-bit hashtextextended() values, so a clash with those is astronomically unlikely but
# not impossible. It would only make one wait for the other.
SYNC_REQUEST_LOCK = 0x73796E635F726571  # "sync_req"


@dataclass(frozen=True)
class SyncOutcome:
    started: bool
    execution: str | None
    retry_after: int | None


def _seconds_until(now: dt.datetime, then: dt.datetime) -> int:
    """Whole seconds from now until then, rounded up, at least 1."""
    return max(1, math.ceil((then - now).total_seconds()))


def sync_wait(now: dt.datetime) -> int | None:
    """Seconds until a sync may start, or None if one may start now."""
    zone = ZoneInfo(settings.TIME_ZONE)
    today = now.astimezone(zone).date()
    midnight = dt.datetime.combine(today, dt.time.min, tzinfo=zone)
    next_midnight = dt.datetime.combine(today + dt.timedelta(days=1), dt.time.min, tzinfo=zone)
    requests = SyncRequest.objects.exclude(status=SyncRequest.Status.FAILED)
    runs = JobRun.objects.filter(name=JobRun.Name.SYNC)

    waits = []
    recent = [
        *requests.filter(requested_at__gt=now - SYNC_GAP).values_list("requested_at", flat=True),
        *runs.filter(started_at__gt=now - SYNC_GAP).values_list("started_at", flat=True),
    ]
    if recent:
        waits.append(_seconds_until(now, max(recent) + SYNC_GAP))
    if (
        requests.filter(requested_at__gte=midnight).count() >= ON_DEMAND_PER_DAY
        or runs.filter(started_at__gte=midnight).count() >= RUNS_PER_DAY
    ):
        waits.append(_seconds_until(now, next_midnight))
    return max(waits) if waits else None


def request_sync(*, now: dt.datetime, runner: Callable[[], str]) -> SyncOutcome:
    """Start the sync job unless the limits say no.

    The check and the `pending` row share one transaction under an advisory lock, so two
    concurrent calls queue and the second sees the first's row. The row is committed
    before `runner` is called, so a call made while the job is starting sees it too.
    A `RunApiError` marks the row failed, which frees the slot, and is re-raised. A row
    left `pending` past `PENDING_CUTOFF` (the API died mid-call) is marked failed here
    first, even when the call is then refused, so it never holds the hour or the day.

    That commit is why the first block is durable: inside an outer transaction the row
    would stay invisible until the caller commits, so the call raises `RuntimeError`
    before anything starts. The execution name comes back as stored, cut to its column.
    """
    with transaction.atomic(durable=True):
        with connection.cursor() as cur:
            cur.execute("select pg_advisory_xact_lock(%s)", [SYNC_REQUEST_LOCK])
        stale = SyncRequest.objects.filter(
            status=SyncRequest.Status.PENDING, requested_at__lt=now - PENDING_CUTOFF
        ).update(status=SyncRequest.Status.FAILED)
        if stale:
            logger.warning("marked %d stale pending sync requests failed", stale)
        wait = sync_wait(now)
        if wait is not None:
            return SyncOutcome(started=False, execution=None, retry_after=wait)
        row = SyncRequest.objects.create(requested_at=now, status=SyncRequest.Status.PENDING)
    try:
        execution = runner()
    except RunApiError as exc:
        logger.warning("sync request %s failed: %s, status %s", row.pk, exc.code, exc.status)
        with transaction.atomic():
            row.status = SyncRequest.Status.FAILED
            row.save(update_fields=["status"])
        raise
    with transaction.atomic():
        row.status = SyncRequest.Status.STARTED
        row.execution = execution[:200]
        row.save(update_fields=["status", "execution"])
    return SyncOutcome(started=True, execution=row.execution, retry_after=None)
