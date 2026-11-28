from dataclasses import dataclass, field
from datetime import date

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError

from ledger.pipeline import StageContext, StageResult
from ops import stages
from ops.models import JobRun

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
