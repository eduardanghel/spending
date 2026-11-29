"""Runs a job's stages and records the outcome as a JobRun."""

import logging
from collections.abc import Sequence

from django.db import transaction
from django.utils import timezone

from ledger.pipeline import Stage, StageContext, StageFailed, StageResult, run_stages
from ops.models import JobRun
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
