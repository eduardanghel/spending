"""Runs the sync pipeline stages in order and stops at the first failure."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from typing import Protocol

from spending.errors import SafeError


@dataclass(frozen=True)
class StageContext:
    connection_ids: tuple[int, ...] = ()
    since: date | None = None
    until: date | None = None


@dataclass(frozen=True)
class StageResult:
    name: str
    ok: bool
    counts: Mapping[str, int]


class Stage(Protocol):
    name: str

    def run(self, ctx: StageContext) -> StageResult: ...


class StageError(SafeError):
    """A stage found a bug-level problem and stops the run. Message: ids, codes, counts only."""


class NormaliseError(StageError):
    """A stored transaction window is malformed: a bug, not a bank outage. Message: its id."""


class StageFailed(Exception):
    def __init__(self, stage: str, results: list[StageResult]) -> None:
        super().__init__(f"stage {stage} failed")
        self.stage = stage
        self.results = results


def run_stages(stages: Sequence[Stage], ctx: StageContext) -> list[StageResult]:
    results: list[StageResult] = []
    for stage in stages:
        try:
            results.append(stage.run(ctx))
        except Exception as exc:
            raise StageFailed(stage.name, results) from exc
    return results
