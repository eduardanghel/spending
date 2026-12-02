import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest

from tests.pipeline.flaky_gh import ERROR, make_flaky

SCRIPT = Path(__file__).resolve().parents[2] / "pipeline/scripts/apply-plan.py"


@pytest.fixture
def apply_plan(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    monkeypatch.setenv("GITHUB_REPOSITORY", "owner/repo")
    spec = importlib.util.spec_from_file_location("apply_plan", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_dependency_on_a_key_in_the_same_file(apply_plan: ModuleType) -> None:
    assert apply_plan.dep_number("M2-2", {"M2-2": 20}, {"M2-2": 99}) == 20


def test_dependency_on_an_issue_the_file_does_not_list(apply_plan: ModuleType) -> None:
    # A corrections file lists only the issues it changes (#91 depended on M2-1).
    assert apply_plan.dep_number("M2-1", {"M2-2": 20}, {"M2-1": 16}) == 16


def test_dependency_by_issue_number(apply_plan: ModuleType) -> None:
    assert apply_plan.dep_number("#16", {}, {}) == 16
    assert apply_plan.dep_number(16, {}, {}) == 16


def test_unknown_dependency_names_itself(apply_plan: ModuleType) -> None:
    with pytest.raises(ValueError, match="'M9-9'"):
        apply_plan.dep_number("M9-9", {}, {})


# --- main, against a fake gh -------------------------------------------------------------

FAKE_GH = r"""#!/usr/bin/env python3
import json, os, sys
args = sys.argv[1:]
if "--body-file" in args:  # logged as the text it holds
    i = args.index("--body-file") + 1
    with open(args[i], encoding="utf-8") as f:
        args[i] = f.read()
with open(os.environ["FAKE_LOG"], "a") as f:
    f.write(json.dumps(args) + "\n")
if args[:2] == ["issue", "list"]:
    print("[]")
elif args[:2] == ["issue", "create"]:
    print("https://github.com/owner/repo/issues/101")
"""

PLAN = {
    "milestone": "M3 Insights",
    "issues": [{"key": "M3-1", "title": "Cache FX rates", "body": "Why.", "depends_on": []}],
}


def _main(
    tmp_path: Path, flaky: tuple[str, int] | tuple[str, int, str] | None = None
) -> tuple[subprocess.CompletedProcess[str], list[list[str]]]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "gh").write_text(FAKE_GH)
    (bin_dir / "gh").chmod(0o755)
    if flaky:
        make_flaky(bin_dir, *flaky)
    plan = tmp_path / "plan.json"
    plan.write_text(json.dumps(PLAN))
    log = tmp_path / "calls.log"
    log.touch()
    proc = subprocess.run(
        [sys.executable, "-I", str(SCRIPT), str(plan)],
        capture_output=True,
        text=True,
        timeout=30,
        env={
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "GITHUB_REPOSITORY": "owner/repo",
            "FAKE_LOG": str(log),
            "RETRY_SLEEP": "0",
        },
    )
    return proc, [json.loads(ln) for ln in log.read_text().splitlines()]


def _verbs(calls: list[list[str]]) -> list[str]:
    return [" ".join(c[:2]) for c in calls]


def test_main_creates_and_writes_each_issue(tmp_path: Path) -> None:
    proc, calls = _main(tmp_path)
    assert proc.returncode == 0, proc.stderr
    assert _verbs(calls).count("issue create") == 1
    edit = next(c for c in calls if c[:2] == ["issue", "edit"])
    assert "<!-- plan-key: M3-1 -->" in edit[edit.index("--body-file") + 1]


def test_main_retries_a_call_that_fails_for_a_moment(tmp_path: Path) -> None:
    proc, calls = _main(tmp_path, flaky=("issue list", 1))
    assert proc.returncode == 0, proc.stderr
    assert ERROR in proc.stderr  # the failure that was retried is still reported
    assert _verbs(calls).count("issue create") == 1


def test_main_reports_what_gh_said_when_a_call_keeps_failing(tmp_path: Path) -> None:
    proc, calls = _main(tmp_path, flaky=("issue list", 99))
    assert proc.returncode != 0
    assert f"apply-plan: gh issue list failed: {ERROR}" in proc.stderr
    assert "issue create" not in _verbs(calls)


def test_main_does_not_repeat_a_create_that_failed(tmp_path: Path) -> None:
    # The create may have landed anyway. A rerun finds it by its plan key instead.
    proc, calls = _main(tmp_path, flaky=("issue create", 99))
    assert proc.returncode != 0
    assert (tmp_path / "bin" / "gh-failures-left").read_text() == "98"
    assert "issue edit" not in _verbs(calls)


# What gh says when asked to remove a label the repo doesn't have.
NO_DRAFT = "'draft' not found"


def _edits(calls: list[list[str]]) -> list[list[str]]:
    return [c for c in calls if c[:2] == ["issue", "edit"]]


def test_main_drops_label_removals_when_the_label_is_missing(tmp_path: Path) -> None:
    # The fake logs only calls that get past the failures, so the one edit it logged is
    # the one sent without removals, straight after gh said the label wasn't there.
    proc, calls = _main(tmp_path, flaky=("issue edit", 1, NO_DRAFT))
    assert proc.returncode == 0, proc.stderr
    assert (tmp_path / "bin" / "gh-failures-left").read_text() == "0"
    edits = _edits(calls)
    assert len(edits) == 1
    assert "--remove-label" not in edits[0]
    assert "ready" in edits[0]
    assert "failed" not in proc.stderr  # expected, so not reported as an error


def test_main_keeps_label_removals_when_the_edit_fails_for_a_moment(tmp_path: Path) -> None:
    proc, calls = _main(tmp_path, flaky=("issue edit", 2))
    assert proc.returncode == 0, proc.stderr
    assert ERROR in proc.stderr  # the failures that were retried are still reported
    edits = _edits(calls)
    assert len(edits) == 1
    assert edits[0][edits[0].index("--remove-label") + 1] == "draft"


def test_main_fails_when_the_edit_keeps_failing(tmp_path: Path) -> None:
    proc, calls = _main(tmp_path, flaky=("issue edit", 99))
    assert proc.returncode != 0
    assert f"apply-plan: gh issue edit failed: {ERROR}" in proc.stderr
    assert _edits(calls) == []  # never sent without the removals
    assert (tmp_path / "bin" / "gh-failures-left").read_text() == "95"  # four tries, no more
