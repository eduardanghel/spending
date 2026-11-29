"""peak-runs.py: the daily summary's runs started and peak concurrency."""

import importlib.util
import json
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "pipeline/scripts/peak-runs.py"
NOW = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)


@pytest.fixture
def peak_runs() -> ModuleType:
    spec = importlib.util.spec_from_file_location("peak_runs", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _run(start: str, end: str, status: str = "completed") -> dict[str, str]:
    return {
        "createdAt": f"2026-11-29T{start}:00Z",
        "updatedAt": f"2026-11-29T{end}:00Z",
        "status": status,
    }


def test_two_of_three_overlapping_is_a_peak_of_two(peak_runs: ModuleType) -> None:
    runs = [_run("08:00", "08:30"), _run("08:20", "08:50"), _run("09:00", "09:10")]
    assert peak_runs.peak(runs, NOW) == 2


def test_runs_that_only_touch_dont_overlap(peak_runs: ModuleType) -> None:
    runs = [_run("08:00", "08:30"), _run("08:30", "09:00")]
    assert peak_runs.peak(runs, NOW) == 1


def test_a_run_still_going_lasts_until_now(peak_runs: ModuleType) -> None:
    # Its updatedAt is only its last change, so it overlaps the run that started later.
    runs = [_run("08:00", "08:05", status="in_progress"), _run("11:00", "11:30")]
    assert peak_runs.peak(runs, NOW) == 2


def test_no_runs_is_a_peak_of_zero(peak_runs: ModuleType) -> None:
    assert peak_runs.peak([], NOW) == 0


def test_prints_both_facts() -> None:
    runs = [_run("08:00", "08:30"), _run("08:20", "08:50"), _run("09:00", "09:10")]
    out = subprocess.run(
        [sys.executable, "-I", str(SCRIPT)],
        input=json.dumps(runs),
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert out == "Agent runs started: 3\nPeak concurrency: 2 runs at once\n"
