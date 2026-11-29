import logging
import uuid

import psycopg
import pytest
from django.core.management import call_command
from django.db.backends.base.base import BaseDatabaseWrapper
from django.utils import timezone

from tests.acceptance.conftest import logging_to_real_stdout

STAGE_NAMES = [
    "ingest",
    "normalise",
    "balances",
    "valuations",
    "fx",
    "transfers",
    "flow_kind",
    "categorise",
    "refunds",
    "subscriptions",
    "trips",
    "alerts",
]


def test_sync_stage_order(django_settings: None) -> None:
    from ops import stages

    assert [s.name for s in stages.SYNC_STAGES] == STAGE_NAMES


def test_daily_task_list(django_settings: None) -> None:
    from ops import stages

    names = [t.name for t in stages.DAILY_TASKS]
    assert "valuation_reminders" in names
    assert names.index("valuation_reminders") > names.index("fx_rates")


def test_sync_runs_ok(db_connection: BaseDatabaseWrapper) -> None:
    from ops.models import JobRun

    begun = timezone.now()
    try:
        call_command("sync", "--trigger", "acceptance", "--lock-wait", "600")
        newest = (
            JobRun.objects.filter(
                name=JobRun.Name.SYNC, trigger=JobRun.Trigger.ACCEPTANCE, started_at__gte=begun
            )
            .order_by("-started_at")
            .first()
        )
        assert newest is not None, "sync left no acceptance JobRun"
        assert newest.status == JobRun.Status.OK, f"sync run is {newest.status}"
        assert [e["name"] for e in newest.stages] == STAGE_NAMES
    finally:
        JobRun.objects.filter(trigger=JobRun.Trigger.ACCEPTANCE, started_at__gte=begun).delete()


def test_banksync_migration_left_no_old_types(db_connection: BaseDatabaseWrapper) -> None:
    # By type, never by name (#91): whatever institutions staging holds, none is still
    # on an aggregator the app no longer has a connector for.
    from connections.models import Institution

    assert not Institution.objects.filter(
        connector_type__in=["enable_banking", "simplefin"]
    ).exists()


def test_lock_skips_a_second_run(db_connection: BaseDatabaseWrapper) -> None:
    from ops.models import JobRun

    s = db_connection.settings_dict
    holder = psycopg.connect(
        dbname=s["NAME"],
        user=s["USER"],
        password=s["PASSWORD"],
        host=s["HOST"],
        port=s["PORT"] or None,
        autocommit=True,
    )
    begun = timezone.now()
    try:
        row = holder.execute("select pg_try_advisory_lock(hashtext('job:' || %s))", ["sync"])
        assert row.fetchone() == (True,), "could not take the sync lock to hold it"
        call_command("sync", "--trigger", "acceptance")
        runs = list(
            JobRun.objects.filter(
                name=JobRun.Name.SYNC, trigger=JobRun.Trigger.ACCEPTANCE, started_at__gte=begun
            )
        )
        assert [r.status for r in runs] == [JobRun.Status.SKIPPED]
    finally:
        holder.close()
        JobRun.objects.filter(
            name=JobRun.Name.SYNC,
            trigger=JobRun.Trigger.ACCEPTANCE,
            status=JobRun.Status.SKIPPED,
            started_at__gte=begun,
        ).delete()


def test_redacted_exception_reaches_the_log(
    django_settings: None, capsys: pytest.CaptureFixture[str]
) -> None:
    import json

    # Built at runtime: a literal in the raise line would show in the traceback source.
    token = "ZZCANARY" + uuid.uuid4().hex
    with logging_to_real_stdout("acceptance", capsys) as (logger, out):
        try:
            raise ValueError(token)
        except ValueError:
            logger.exception("acceptance redaction check")

    written = out.written.getvalue()
    assert token not in written
    payload = json.loads(written.splitlines()[1])
    assert "ValueError: <redacted>" in payload["stack_trace"]
    assert logging.getLevelName(logging.ERROR) == payload["severity"]
    print("canary(reversed)=" + token[::-1])
