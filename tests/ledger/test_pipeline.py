from dataclasses import dataclass, field
from datetime import date

import pytest

from ledger.pipeline import StageContext, StageFailed, StageResult, run_stages


@dataclass
class FakeStage:
    name: str
    log: list[str] = field(default_factory=list)
    seen: list[StageContext] = field(default_factory=list)
    error: Exception | None = None

    def run(self, ctx: StageContext) -> StageResult:
        self.log.append(self.name)
        self.seen.append(ctx)
        if self.error is not None:
            raise self.error
        return StageResult(name=self.name, ok=True, counts={"n": 1})


def test_runs_in_order() -> None:
    log: list[str] = []
    stages = [FakeStage("a", log), FakeStage("b", log), FakeStage("c", log)]
    results = run_stages(stages, StageContext())
    assert log == ["a", "b", "c"]
    assert [r.name for r in results] == ["a", "b", "c"]


def test_empty_list_returns_empty() -> None:
    assert run_stages([], StageContext()) == []


def test_stops_at_first_failure_with_results_so_far() -> None:
    log: list[str] = []
    boom = RuntimeError("boom")
    stages = [FakeStage("a", log), FakeStage("b", log, error=boom), FakeStage("c", log)]
    with pytest.raises(StageFailed) as info:
        run_stages(stages, StageContext())
    assert log == ["a", "b"]
    assert info.value.stage == "b"
    assert [r.name for r in info.value.results] == ["a"]
    assert info.value.__cause__ is boom


def test_ctx_passed_through() -> None:
    ctx = StageContext(connection_ids=(1, 2), since=date(2026, 1, 1), until=date(2026, 2, 1))
    stage = FakeStage("a")
    run_stages([stage], ctx)
    assert stage.seen == [ctx]
