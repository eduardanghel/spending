from datetime import timedelta

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db.backends.base.base import BaseDatabaseWrapper
from django.utils import timezone


def _check_job_runs_ok(command: str, name: str) -> None:
    from ops.models import JobRun

    begun = timezone.now()
    try:
        call_command(command, "--trigger", "acceptance", "--lock-wait", "600")
        newest = (
            JobRun.objects.filter(
                name=name, trigger=JobRun.Trigger.ACCEPTANCE, started_at__gte=begun
            )
            .order_by("-started_at")
            .first()
        )
        assert newest is not None, f"{command} left no acceptance JobRun"
        assert newest.status == JobRun.Status.OK, f"{command} run is {newest.status}"
        assert newest.finished_at is not None
    finally:
        JobRun.objects.filter(trigger=JobRun.Trigger.ACCEPTANCE, started_at__gte=begun).delete()


def test_sync_command_runs_ok(db_connection: BaseDatabaseWrapper) -> None:
    _check_job_runs_ok("sync", "sync")


def test_daily_command_runs_ok(db_connection: BaseDatabaseWrapper) -> None:
    _check_job_runs_ok("daily", "daily")


def test_unknown_stage_exits_2(db_connection: BaseDatabaseWrapper) -> None:
    from ops.models import JobRun

    begun = timezone.now()
    try:
        with pytest.raises(CommandError) as excinfo:
            call_command("sync", "--stage", "no-such-stage", "--trigger", "acceptance")
        assert excinfo.value.returncode == 2
        created = JobRun.objects.filter(
            trigger=JobRun.Trigger.ACCEPTANCE, started_at__gte=begun
        ).count()
        assert created == 0, "an unknown stage should not record a JobRun"
    finally:
        JobRun.objects.filter(trigger=JobRun.Trigger.ACCEPTANCE, started_at__gte=begun).delete()


def test_scheduled_sync_is_recent_once_started(db_connection: BaseDatabaseWrapper) -> None:
    from ops.models import JobRun

    newest = (
        JobRun.objects.filter(name=JobRun.Name.SYNC, trigger=JobRun.Trigger.SCHEDULER)
        .order_by("-started_at")
        .first()
    )
    if newest is None:
        pytest.skip("no scheduled sync run yet")
    age = timezone.now() - newest.started_at
    assert age <= timedelta(hours=7), f"newest scheduled sync started {age} ago"
