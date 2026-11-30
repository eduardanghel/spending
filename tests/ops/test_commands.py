import threading
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import date

import psycopg
import pytest
from django.conf import settings
from django.core.management import call_command
from django.core.management.base import CommandError

from ledger.pipeline import StageContext, StageResult
from ops import stages
from ops.models import JobRun
from tests.test_infra_run import job_command_args

pytestmark = pytest.mark.django_db


@dataclass
class FakeStage:
    name: str
    ok: bool = True
    raises: bool = False
    counts: dict[str, int] = field(default_factory=lambda: {"rows": 3})
    seen: list[StageContext] = field(default_factory=list)

    def run(self, ctx: StageContext) -> StageResult:
        self.seen.append(ctx)
        if self.raises:
            raise RuntimeError("secret merchant text")
        return StageResult(self.name, self.ok, self.counts)


@pytest.mark.parametrize(("job", "trigger"), [("sync", "manual"), ("sync_scheduled", "scheduler")])
def test_each_sync_job_records_its_trigger(
    monkeypatch: pytest.MonkeyPatch, job: str, trigger: str
) -> None:
    # Runs the command with the args Terraform gives each job: POST /sync starts `sync`
    # without overrides, and Cloud Scheduler starts `sync-scheduled` (spec 4.12).
    monkeypatch.setattr(stages, "SYNC_STAGES", [])
    call_command(*job_command_args(job))
    assert JobRun.objects.get().trigger == trigger


def test_sync_with_no_stages_records_ok_run(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(stages, "SYNC_STAGES", [])
    call_command("sync")
    run = JobRun.objects.get()
    assert (run.name, run.trigger, run.status) == ("sync", "manual", "ok")
    assert run.stages == []
    assert run.finished_at is not None


def test_failing_stage_marks_run_failed_and_exits_1(monkeypatch: pytest.MonkeyPatch) -> None:
    first, bad, never = FakeStage("a"), FakeStage("b", raises=True), FakeStage("c")
    monkeypatch.setattr(stages, "SYNC_STAGES", [first, bad, never])
    with pytest.raises(CommandError) as err:
        call_command("sync")
    assert err.value.returncode == 1
    run = JobRun.objects.get()
    assert run.status == "failed"
    assert run.finished_at is not None
    assert run.stages == [
        {"name": "a", "ok": True, "counts": {"rows": 3}},
        {"name": "b", "ok": False, "counts": {}},
    ]
    assert never.seen == []
    assert "secret merchant text" not in str(run.stages)


def test_stage_reporting_not_ok_marks_run_failed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(stages, "SYNC_STAGES", [FakeStage("a", ok=False)])
    with pytest.raises(CommandError) as err:
        call_command("sync")
    assert err.value.returncode == 1
    assert JobRun.objects.get().status == "failed"


def test_unknown_stage_exits_2_with_valid_names(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(stages, "SYNC_STAGES", [FakeStage("fetch"), FakeStage("match")])
    with pytest.raises(CommandError) as err:
        call_command("sync", stage="nope")
    assert err.value.returncode == 2
    assert "unknown stage nope" in str(err.value)
    assert "fetch" in str(err.value)
    assert "match" in str(err.value)
    assert JobRun.objects.count() == 0


def test_stage_option_narrows_the_list(monkeypatch: pytest.MonkeyPatch) -> None:
    a, b = FakeStage("a"), FakeStage("b")
    monkeypatch.setattr(stages, "SYNC_STAGES", [a, b])
    call_command("sync", stage="b")
    assert a.seen == []
    assert len(b.seen) == 1


def test_since_is_passed_to_ctx(monkeypatch: pytest.MonkeyPatch) -> None:
    a = FakeStage("a")
    monkeypatch.setattr(stages, "SYNC_STAGES", [a])
    call_command("sync", "--since", "2026-03-01", "--trigger", "acceptance")
    assert a.seen[0].since == date(2026, 3, 1)
    assert JobRun.objects.get().trigger == "acceptance"


def test_jobrun_stages_hold_only_name_ok_counts(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(stages, "SYNC_STAGES", [FakeStage("a"), FakeStage("b")])
    call_command("sync")
    for entry in JobRun.objects.get().stages:
        assert set(entry) == {"name", "ok", "counts"}
        assert type(entry["counts"]) is dict


def test_daily_records_run(monkeypatch: pytest.MonkeyPatch) -> None:
    task = FakeStage("fx")
    monkeypatch.setattr(stages, "DAILY_TASKS", [task])
    call_command("daily", "--trigger", "scheduler")
    run = JobRun.objects.get()
    assert (run.name, run.trigger, run.status) == ("daily", "scheduler", "ok")
    assert run.stages == [{"name": "fx", "ok": True, "counts": {"rows": 3}}]


@pytest.fixture
def held_sync_lock() -> Iterator[None]:
    db = settings.DATABASES["default"]
    conn = psycopg.connect(
        dbname=db["NAME"],
        user=db["USER"],
        password=db["PASSWORD"],
        host=db["HOST"],
        port=db["PORT"] or None,
        autocommit=True,
    )
    conn.execute("select pg_advisory_lock(hashtext('job:' || %s))", ("sync",))
    yield
    conn.close()


@pytest.mark.django_db(transaction=True)
def test_second_sync_is_skipped_while_locked(
    monkeypatch: pytest.MonkeyPatch, held_sync_lock: None, caplog: pytest.LogCaptureFixture
) -> None:
    stage = FakeStage("a")
    monkeypatch.setattr(stages, "SYNC_STAGES", [stage])
    with caplog.at_level("WARNING"):
        call_command("sync")  # exits 0: no CommandError
    run = JobRun.objects.get()
    assert (run.name, run.status, run.stages) == ("sync", "skipped", [])
    assert run.finished_at is not None
    assert stage.seen == []
    assert "sync skipped: another run holds the lock" in caplog.text


@pytest.mark.django_db(transaction=True)
def test_daily_is_skipped_while_its_lock_is_held(monkeypatch: pytest.MonkeyPatch) -> None:
    task = FakeStage("t")
    monkeypatch.setattr(stages, "DAILY_TASKS", [task])
    db = settings.DATABASES["default"]
    with psycopg.connect(
        dbname=db["NAME"],
        user=db["USER"],
        password=db["PASSWORD"],
        host=db["HOST"],
        port=db["PORT"] or None,
        autocommit=True,
    ) as other:
        other.execute("select pg_advisory_lock(hashtext('job:' || %s))", ("daily",))
        call_command("daily")  # exits 0: no CommandError
    run = JobRun.objects.get()
    assert (run.name, run.status, run.stages) == ("daily", "skipped", [])
    assert task.seen == []


@pytest.mark.django_db(transaction=True)
def test_lock_wait_gets_the_lock_once_released(monkeypatch: pytest.MonkeyPatch) -> None:
    stage = FakeStage("a")
    monkeypatch.setattr(stages, "SYNC_STAGES", [stage])
    db = settings.DATABASES["default"]
    other = psycopg.connect(
        dbname=db["NAME"],
        user=db["USER"],
        password=db["PASSWORD"],
        host=db["HOST"],
        port=db["PORT"] or None,
        autocommit=True,
    )
    other.execute("select pg_advisory_lock(hashtext('job:' || %s))", ("sync",))
    threading.Timer(0.5, other.close).start()
    call_command("sync", "--lock-wait", "10")
    assert JobRun.objects.get().status == "ok"
    assert len(stage.seen) == 1


def test_sync_passes_until_to_the_context(monkeypatch: pytest.MonkeyPatch) -> None:
    stage = FakeStage("a")
    monkeypatch.setattr(stages, "SYNC_STAGES", [stage])
    call_command("sync", "--until", "2026-03-31")
    assert stage.seen[0].until == date(2026, 3, 31)


def test_real_stage_lists_include_valuations_and_reminders() -> None:
    assert [s.name for s in stages.SYNC_STAGES] == [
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
    assert [s.name for s in stages.DAILY_TASKS][-4:] == [
        "valuation_reminders",
        "subscriptions",
        "promo_warnings",
        "digests",
    ]
