"""collect-followups.py: appending a merged PR's follow-ups to the one rolling tracker."""

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "pipeline/scripts/collect-followups.py"

TRACKER = """Non-blocking follow-ups from merged PRs.

- [ ] Cache the FX table (from #12)
- [x] Rename `rules.py` helpers (from #14)
"""


@pytest.fixture
def collect(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    monkeypatch.setenv("GITHUB_REPOSITORY", "owner/repo")
    spec = importlib.util.spec_from_file_location("collect_followups", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _checklist(body: str) -> list[str]:
    return [ln for ln in body.splitlines() if ln.lstrip().startswith(("- [ ]", "- [x]"))]


def test_appends_new_items(collect: ModuleType) -> None:
    body = collect.append_items(TRACKER, ["Retry the bank sync", "Log fewer fields"], 20)
    assert _checklist(body)[-2:] == [
        "- [ ] Retry the bank sync (from #20)",
        "- [ ] Log fewer fields (from #20)",
    ]


def test_skips_items_already_present_even_if_ticked(collect: ModuleType) -> None:
    body = collect.append_items(TRACKER, ["Cache the FX table", "Rename `rules.py` helpers"], 20)
    assert body == TRACKER


def test_skip_ignores_case_whitespace_and_source_suffix(collect: ModuleType) -> None:
    items = ["  cache   the fx TABLE ", "rename `rules.py`  helpers (from #99)", "New thing"]
    body = collect.append_items(TRACKER, items, 20)
    assert _checklist(body)[2:] == ["- [ ] New thing (from #20)"]


def test_skips_repeats_within_one_pr(collect: ModuleType) -> None:
    body = collect.append_items(TRACKER, ["New thing", "new  thing"], 20)
    assert _checklist(body)[2:] == ["- [ ] New thing (from #20)"]


def test_keeps_existing_lines_unchanged(collect: ModuleType) -> None:
    body = collect.append_items(TRACKER, ["Retry the bank sync"], 20)
    assert body.startswith(TRACKER.rstrip())
    assert _checklist(body)[: len(_checklist(TRACKER))] == _checklist(TRACKER)


def test_no_new_items_leaves_the_body_alone(collect: ModuleType) -> None:
    assert collect.append_items(TRACKER, [], 20) == TRACKER


def test_a_bullet_carrying_a_marker_lands_inert(collect: ModuleType) -> None:
    body = collect.append_items(TRACKER, ["Fix it <!-- plan-key: M3-1 --> cc @eduardanghel"], 20)
    last = _checklist(body)[-1]
    assert "<!--" not in last
    assert "@" not in last


# --- main, against a fake gh that can drop a write -----------------------------------------

FAKE_GH = r"""#!/usr/bin/env python3
import json, os, sys
args = sys.argv[1:]
path = os.environ["FAKE_STATE"]
with open(path) as f:
    state = json.load(f)
state["calls"].append(args)
out = ""


def given_body(args):
    if "--body-file" in args:
        with open(args[args.index("--body-file") + 1], encoding="utf-8") as f:
            return f.read()
    return args[args.index("--body") + 1]


if args[:2] == ["pr", "view"] and state.get("fail_view", 0) > 0:
    state["fail_view"] -= 1  # a transient API error, as right after a merge
    with open(path, "w") as f:
        json.dump(state, f)
    print("HTTP 502: Bad Gateway (https://api.github.com/graphql)", file=sys.stderr)
    sys.exit(1)
if args[:2] == ["pr", "view"]:
    out = json.dumps({"body": "## Follow-ups\n- Retry the bank sync\n", "comments": []})
elif args[:2] == ["issue", "list"]:
    open_trackers = [] if state["body"] is None else [state["body"]]
    out = json.dumps([{"number": 88, "title": "Follow-ups", "body": b} for b in open_trackers])
elif args[:2] == ["issue", "create"]:
    state["body"] = given_body(args)
elif args[:2] == ["issue", "edit"]:
    if state["drop"] > 0:
        state["drop"] -= 1  # a concurrent write that lands over ours
    else:
        state["body"] = given_body(args)
with open(path, "w") as f:
    json.dump(state, f)
print(out)
"""


def _main(
    tmp_path: Path, drop: int, fail_view: int = 0, body: str | None = TRACKER, **env: str
) -> tuple[subprocess.CompletedProcess[str], dict[str, Any]]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "gh").write_text(FAKE_GH)
    (bin_dir / "gh").chmod(0o755)
    state = tmp_path / "state.json"
    state.write_text(json.dumps({"calls": [], "body": body, "drop": drop, "fail_view": fail_view}))
    proc = subprocess.run(
        [sys.executable, "-I", str(SCRIPT), "20"],
        capture_output=True,
        text=True,
        timeout=30,
        env={
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "GITHUB_REPOSITORY": "owner/repo",
            "FAKE_STATE": str(state),
            "RETRY_SLEEP": "0",
            **env,
        },
    )
    return proc, json.loads(state.read_text())


def test_main_writes_again_when_its_append_was_lost(tmp_path: Path) -> None:
    proc, state = _main(tmp_path, drop=1)
    assert proc.returncode == 0, proc.stderr
    assert "- [ ] Retry the bank sync (from #20)" in state["body"]
    assert sum(c[:2] == ["issue", "edit"] for c in state["calls"]) == 2


def test_a_new_tracker_states_the_backlog_rule(tmp_path: Path) -> None:
    # Triage runs while the follow-up backlog is short, not only when nothing is being built.
    proc, state = _main(tmp_path, drop=0, body=None)
    assert proc.returncode == 0, proc.stderr
    assert sum(c[:2] == ["issue", "create"] for c in state["calls"]) == 1
    intro = state["body"].split("\n- [ ]")[0]
    assert intro.startswith("Non-blocking follow-ups from merged PRs.")
    rule = "fewer follow-up issues are waiting or being built than there are ordinary run slots"
    assert rule in intro
    assert "When no follow-up issue is being built" not in intro
    assert "- [ ] Retry the bank sync (from #20)" in state["body"]


def test_main_appends_to_a_tracker_bigger_than_one_argument_can_hold(tmp_path: Path) -> None:
    # Linux caps one argv string at 128 KiB, and the append-only tracker outgrew that, so
    # passing its body as `--body` failed with "Argument list too long" (#351).
    line = "- [x] An old follow-up that was already triaged into an issue long ago (from #1)\n"
    big = TRACKER + line * (140 * 1024 // len(line))
    assert len(big.encode()) > 128 * 1024
    proc, state = _main(tmp_path, drop=0, body=big)
    assert proc.returncode == 0, proc.stderr
    assert state["body"].startswith(big.rstrip())
    assert state["body"].endswith("- [ ] Retry the bank sync (from #20)\n")


def test_a_new_tracker_is_written_from_a_file_too(tmp_path: Path) -> None:
    proc, state = _main(tmp_path, drop=0, body=None)
    assert proc.returncode == 0, proc.stderr
    create = next(c for c in state["calls"] if c[:2] == ["issue", "create"])
    assert "--body-file" in create
    assert "--body" not in create


def test_main_fails_when_every_write_is_lost(tmp_path: Path) -> None:
    proc, state = _main(tmp_path, drop=9)
    assert proc.returncode != 0
    assert sum(c[:2] == ["issue", "edit"] for c in state["calls"]) == 3


def test_main_retries_a_read_that_fails_for_a_moment(tmp_path: Path) -> None:
    proc, state = _main(tmp_path, drop=0, fail_view=1)
    assert proc.returncode == 0, proc.stderr
    assert "- [ ] Retry the bank sync (from #20)" in state["body"]
    assert sum(c[:2] == ["pr", "view"] for c in state["calls"]) == 2


def test_main_reports_what_gh_said_when_a_read_keeps_failing(tmp_path: Path) -> None:
    proc, state = _main(tmp_path, drop=0, fail_view=99)
    assert proc.returncode != 0
    assert "HTTP 502: Bad Gateway" in proc.stderr
    assert "gh pr view" in proc.stderr
    assert state["body"] == TRACKER


def test_main_touches_nothing_in_a_dry_run(tmp_path: Path) -> None:
    # The orchestrator's dry runs call the real script, so it must not read or write.
    proc, state = _main(tmp_path, drop=0, DRY_RUN="true")
    assert proc.returncode == 0, proc.stderr
    assert state["calls"] == []
