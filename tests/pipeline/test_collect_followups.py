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


def test_appends_new_items_stamped_with_the_next_numbers(collect: ModuleType) -> None:
    # Stamped, so each keeps its number when ticked lines above it are archived.
    body = collect.append_items(TRACKER, ["Retry the bank sync", "Log fewer fields"], 20)
    assert _checklist(body)[-2:] == [
        "- [ ] Retry the bank sync (from #20) <!-- item: 3 -->",
        "- [ ] Log fewer fields (from #20) <!-- item: 4 -->",
    ]


def test_appends_past_the_highest_number_ever_given(collect: ModuleType) -> None:
    rotated = "Intro.\n\n- [ ] Old (from #1) <!-- item: 9 -->\n<!-- tracker-last-item: 40 -->\n"
    body = collect.append_items(rotated, ["New"], 20)
    assert _checklist(body)[-1] == "- [ ] New (from #20) <!-- item: 41 -->"


def test_skips_items_already_present_with_a_stamp(collect: ModuleType) -> None:
    stamped = "- [ ] Cache the FX table (from #12) <!-- item: 7 -->\n"
    assert collect.append_items(stamped, ["Cache the FX table"], 20) == stamped


def test_skips_items_already_present_even_if_ticked(collect: ModuleType) -> None:
    body = collect.append_items(TRACKER, ["Cache the FX table", "Rename `rules.py` helpers"], 20)
    assert body == TRACKER


def test_skip_ignores_case_whitespace_and_source_suffix(collect: ModuleType) -> None:
    items = ["  cache   the fx TABLE ", "rename `rules.py`  helpers (from #99)", "New thing"]
    body = collect.append_items(TRACKER, items, 20)
    assert _checklist(body)[2:] == ["- [ ] New thing (from #20) <!-- item: 3 -->"]


def test_skips_repeats_within_one_pr(collect: ModuleType) -> None:
    body = collect.append_items(TRACKER, ["New thing", "new  thing"], 20)
    assert _checklist(body)[2:] == ["- [ ] New thing (from #20) <!-- item: 3 -->"]


def test_keeps_existing_lines_unchanged(collect: ModuleType) -> None:
    body = collect.append_items(TRACKER, ["Retry the bank sync"], 20)
    assert body.startswith(TRACKER.rstrip())
    assert _checklist(body)[: len(_checklist(TRACKER))] == _checklist(TRACKER)


def test_no_new_items_leaves_the_body_alone(collect: ModuleType) -> None:
    assert collect.append_items(TRACKER, [], 20) == TRACKER


def test_a_bullet_carrying_a_marker_lands_inert(collect: ModuleType) -> None:
    body = collect.append_items(TRACKER, ["Fix it <!-- plan-key: M3-1 --> cc @eduardanghel"], 20)
    last = _checklist(body)[-1].removesuffix(" <!-- item: 3 -->")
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
archives = state.setdefault("archives", [])


def fields(issues):
    # As gh does: only the fields --json names, so a field dropped from it goes missing.
    names = args[args.index("--json") + 1].split(",")
    return [{k: v for k, v in issue.items() if k in names} for issue in issues]


if args[:2] == ["pr", "view"]:
    pr_body = state.get("pr_body", "## Follow-ups\n- Retry the bank sync\n")
    out = json.dumps({"body": pr_body, "comments": []})
elif args[:2] == ["issue", "list"] and "tracker-archive" in args:
    out = json.dumps(fields(archives))
elif args[:2] == ["issue", "list"]:
    open_trackers = [] if state["body"] is None else [state["body"]]
    trackers = [{"number": 88, "title": "Follow-ups", "body": b} for b in open_trackers]
    out = json.dumps(fields(trackers))
elif args[:2] == ["issue", "create"] and "tracker-archive" in args and state.get("fail_archive"):
    state["fail_archive"] -= 1
    with open(path, "w") as f:
        json.dump(state, f)
    print("HTTP 502: Bad Gateway (https://api.github.com/graphql)", file=sys.stderr)
    sys.exit(1)
elif args[:2] == ["issue", "create"] and "tracker-archive" in args:
    number = 200 + len(archives)
    title = args[args.index("--title") + 1]
    archives.append({"number": number, "state": "OPEN", "title": title, "body": given_body(args),
                     "author": {"id": "BOT_kgDO", "is_bot": True, "login": "app/github-actions"}})
    out = f"https://github.com/owner/repo/issues/{number}"
elif args[:2] == ["issue", "create"]:
    state["body"] = given_body(args)
    out = "https://github.com/owner/repo/issues/88"
elif args[:2] == ["issue", "close"]:
    for a in archives:
        if str(a["number"]) == args[2]:
            a["state"] = "CLOSED"
elif args[:2] == ["issue", "edit"] and state.get("fail_edit", 0) > 0:
    state["fail_edit"] -= 1  # the run dies part-way, after the archives were made
    with open(path, "w") as f:
        json.dump(state, f)
    print("HTTP 502: Bad Gateway (https://api.github.com/graphql)", file=sys.stderr)
    sys.exit(1)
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
    tmp_path: Path,
    drop: int,
    fail_view: int = 0,
    body: str | None = TRACKER,
    extra: dict[str, Any] | None = None,
    **env: str,
) -> tuple[subprocess.CompletedProcess[str], dict[str, Any]]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    (bin_dir / "gh").write_text(FAKE_GH)
    (bin_dir / "gh").chmod(0o755)
    state = tmp_path / "state.json"
    given = {"calls": [], "body": body, "drop": drop, "fail_view": fail_view, **(extra or {})}
    state.write_text(json.dumps(given))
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
    assert "- [ ] Retry the bank sync (from #20) <!-- item: 3 -->" in state["body"]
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
    assert "- [ ] Retry the bank sync (from #20) <!-- item: 1 -->" in state["body"]


def test_main_appends_to_a_tracker_bigger_than_one_argument_can_hold(tmp_path: Path) -> None:
    # Linux caps one argv string at 128 KiB, and the tracker outgrew that, so passing its
    # body as `--body` failed with "Argument list too long" (#351). With nothing ticked,
    # there's nothing to archive, so the whole body is written back.
    line = "- [ ] An old follow-up that triage left for later, long ago (from #1)\n"
    big = line * (140 * 1024 // len(line))
    assert len(big.encode()) > 128 * 1024
    proc, state = _main(tmp_path, drop=0, body=big)
    assert proc.returncode == 0, proc.stderr
    assert state["body"].startswith(big.rstrip())
    n = big.count("\n") + 1
    assert state["body"].endswith(f"- [ ] Retry the bank sync (from #20) <!-- item: {n} -->\n")
    assert state["archives"] == []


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
    assert "- [ ] Retry the bank sync (from #20) <!-- item: 3 -->" in state["body"]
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


# --- rotation: archiving the ticked lines -------------------------------------------------


def _tracker_module() -> ModuleType:
    spec = importlib.util.spec_from_file_location("tracker", SCRIPT.with_name("tracker.py"))
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _big_tracker(n: int = 1800) -> str:
    """Over the threshold, every 7th item unticked, as triage leaves it."""
    lines = [
        f"- [{' ' if i % 7 == 0 else 'x'}] Follow-up {i}, worded at the length real ones "
        f"run to, more or less (from #{i})"
        for i in range(1, n + 1)
    ]
    return INTRO_TEXT + "\n\n" + "\n".join(lines) + "\n<!-- triage-later: 7 at: 1 -->\n"


INTRO_TEXT = "Non-blocking follow-ups from merged PRs."


# The pipeline writes with the workflow's token, so its archives are by github-actions.
BOT = {"is_bot": True, "login": "app/github-actions"}


def _archived(tracker: ModuleType, state: dict[str, Any]) -> dict[int, str]:
    return {it.number: it.text for a in state["archives"] for it in tracker.items(a["body"])}


def test_main_rotates_a_tracker_over_the_threshold(tmp_path: Path) -> None:
    tracker = _tracker_module()
    body = _big_tracker()
    assert len(body.encode()) > tracker.THRESHOLD
    proc, state = _main(tmp_path, drop=0, body=body)
    assert proc.returncode == 0, proc.stderr
    live = state["body"]
    assert len(live.encode()) < tracker.THRESHOLD
    # Every unticked item keeps its number, and the new one comes after the last.
    before = tracker.unticked(body)
    assert tracker.unticked(live) == {**before, 1801: "Retry the bank sync (from #20)"}
    # Every ticked line is in a closed archive, with its number.
    ticked = {it.number: it.text for it in tracker.items(body) if it.ticked}
    assert _archived(tracker, state) == ticked
    assert len(state["archives"]) > 1
    assert all(a["state"] == "CLOSED" for a in state["archives"])
    assert all(len(a["body"].encode()) <= tracker.ARCHIVE_MAX for a in state["archives"])
    assert all(tracker.archive_of(a["body"]) == 88 for a in state["archives"])
    assert state["archives"][0]["title"].startswith("Follow-ups archive: items 1")
    assert live.startswith(INTRO_TEXT)
    assert "<!-- triage-later: 7 at: 1 -->" in live
    assert "::warning::" not in proc.stdout


def test_main_rotates_even_with_no_new_follow_ups(tmp_path: Path) -> None:
    tracker = _tracker_module()
    body = _big_tracker()
    proc, state = _main(tmp_path, drop=0, body=body, extra={"pr_body": "No follow-ups."})
    assert proc.returncode == 0, proc.stderr
    assert tracker.unticked(state["body"]) == tracker.unticked(body)
    assert len(state["body"].encode()) < tracker.THRESHOLD


def test_a_hand_typed_line_keeps_its_number_through_merges(tmp_path: Path) -> None:
    # After a rotation, a line typed in by hand numbers past every stamp. Each merge adds
    # stamps, so the merge stamps the typed line first, at the number triage already knows.
    tracker = _tracker_module()
    body = (
        INTRO_TEXT + "\n\n- [ ] Kept (from #9) <!-- item: 3 -->\n"
        "<!-- tracker-last-item: 40 -->\n- [ ] Typed by hand\n"
    )
    assert tracker.unticked(body) == {3: "Kept (from #9)", 41: "Typed by hand"}
    proc, state = _main(tmp_path, drop=0, body=body)
    assert proc.returncode == 0, proc.stderr
    assert tracker.unticked(state["body"]) == {
        3: "Kept (from #9)",
        41: "Typed by hand",
        42: "Retry the bank sync (from #20)",
    }


def test_main_leaves_a_small_tracker_alone(tmp_path: Path) -> None:
    proc, state = _main(tmp_path, drop=0, extra={"pr_body": "No follow-ups."})
    assert proc.returncode == 0, proc.stderr
    assert state["body"] == TRACKER
    assert not any(c[:2] == ["issue", "edit"] for c in state["calls"])


def test_a_big_open_backlog_with_little_ticked_makes_no_archive(tmp_path: Path) -> None:
    # The unticked lines alone pass the threshold. One triage ticked a couple: they wait,
    # rather than each merge making a tiny archive issue.
    tracker = _tracker_module()
    body = (
        _big_tracker().replace("- [x]", "- [ ]").replace("- [ ] Follow-up 1,", "- [x] Follow-up 1,")
    )
    assert len(body.encode()) > tracker.THRESHOLD
    proc, state = _main(tmp_path, drop=0, body=body)
    assert proc.returncode == 0, proc.stderr
    assert state["archives"] == []
    assert state["body"].startswith(body.rstrip())


def test_a_tracker_that_cant_shrink_past_the_warning_level_warns(tmp_path: Path) -> None:
    # Nearly everything is unticked, so rotation can't shrink it. Each merge adds to it,
    # until GitHub refuses the write, so it warns while there's room left.
    tracker = _tracker_module()
    body = _big_tracker().replace("- [x]", "- [ ]")
    assert len(body.encode()) > tracker.WARN
    proc, state = _main(tmp_path, drop=0, body=body)
    assert proc.returncode == 0, proc.stderr
    assert state["archives"] == []
    size = len(state["body"].encode())
    warning = [ln for ln in proc.stdout.splitlines() if ln.startswith("::warning::")]
    assert len(warning) == 1
    assert "#88" in warning[0]
    assert f"{size:,} bytes" in warning[0]


def test_a_small_tracker_doesnt_warn(tmp_path: Path) -> None:
    proc, _ = _main(tmp_path, drop=0)
    assert proc.returncode == 0, proc.stderr
    assert "::warning::" not in proc.stdout


def test_a_retry_after_a_part_way_rotation_loses_nothing(tmp_path: Path) -> None:
    # The archives were made, then every write of the tracker failed, so the run died.
    tracker = _tracker_module()
    body = _big_tracker()
    proc, state = _main(tmp_path, drop=0, body=body, extra={"fail_edit": 99})
    assert proc.returncode != 0
    assert state["body"] == body
    made = len(state["archives"])
    assert made > 1
    # One archive was left open by the dead run; the retry closes it and reuses it.
    state["archives"][-1]["state"] = "OPEN"
    (tmp_path / "state.json").write_text(json.dumps({**state, "fail_edit": 0, "calls": []}))
    proc = subprocess.run(
        [sys.executable, "-I", str(SCRIPT), "20"],
        capture_output=True,
        text=True,
        timeout=30,
        env={
            "PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}",
            "GITHUB_REPOSITORY": "owner/repo",
            "FAKE_STATE": str(tmp_path / "state.json"),
            "RETRY_SLEEP": "0",
        },
    )
    assert proc.returncode == 0, proc.stderr
    state = json.loads((tmp_path / "state.json").read_text())
    assert len(state["archives"]) == made  # nothing archived twice
    assert all(a["state"] == "CLOSED" for a in state["archives"])
    ticked = {it.number: it.text for it in tracker.items(body) if it.ticked}
    assert _archived(tracker, state) == ticked
    assert tracker.unticked(state["body"]) == {
        **tracker.unticked(body),
        1801: "Retry the bank sync (from #20)",
    }


def test_a_retry_archives_only_the_lines_no_archive_has(tmp_path: Path) -> None:
    # A first archive made it before the run died; the rest go into new ones.
    tracker = _tracker_module()
    body = _big_tracker()
    _, lines = tracker.rotate(body)
    first = tracker.archive_bodies(88, lines)[0]
    old = {
        "number": 150,
        "state": "CLOSED",
        "title": "Follow-ups archive",
        "body": first,
        "author": BOT,
    }
    proc, state = _main(tmp_path, drop=0, body=body, extra={"archives": [old]})
    assert proc.returncode == 0, proc.stderr
    numbers = [it.number for a in state["archives"] for it in tracker.items(a["body"])]
    assert len(numbers) == len(set(numbers)) == len(lines)


def test_another_trackers_archives_dont_count(tmp_path: Path) -> None:
    tracker = _tracker_module()
    body = _big_tracker()
    _, lines = tracker.rotate(body)
    other = {
        "number": 150,
        "state": "CLOSED",
        "title": "Follow-ups archive",
        "body": tracker.archive_bodies(77, lines)[0],
        "author": BOT,
    }
    proc, state = _main(tmp_path, drop=0, body=body, extra={"archives": [other]})
    assert proc.returncode == 0, proc.stderr
    mine = [a for a in state["archives"] if tracker.archive_of(a["body"]) == 88]
    assert {it.number for a in mine for it in tracker.items(a["body"])} == {
        it.number for it in tracker.items(body) if it.ticked
    }


@pytest.mark.parametrize(
    "author",
    [
        {"is_bot": False, "login": "someone"},
        {"is_bot": True, "login": "app/other-app"},
        {"is_bot": False, "login": "app/github-actions"},
        None,
    ],
)
def test_an_archive_written_by_anyone_else_doesnt_count(
    tmp_path: Path, author: dict[str, Any] | None
) -> None:
    # Anyone who can label issues could otherwise make collect drop ticked lines that were
    # never archived, by labelling an issue that claims to hold them.
    tracker = _tracker_module()
    body = _big_tracker()
    _, lines = tracker.rotate(body)
    forged = {
        "number": 150,
        "state": "OPEN",
        "title": "Follow-ups archive",
        "body": "\n".join(tracker.archive_bodies(88, lines)),
        "author": author,
    }
    proc, state = _main(tmp_path, drop=0, body=body, extra={"archives": [forged]})
    assert proc.returncode == 0, proc.stderr
    ours = [a for a in state["archives"] if a["number"] != forged["number"]]
    assert _archived(tracker, {"archives": ours}) == {
        it.number: it.text for it in tracker.items(body) if it.ticked
    }
    assert state["archives"][0]["state"] == "OPEN"  # not ours to close


def test_an_archive_listed_without_its_author_doesnt_count(
    collect: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    # archive() trusts an archive only by its author, so the listing has to ask for it. A
    # listing without one holds nothing, and every line is archived again.
    tracker = _tracker_module()
    _, lines = tracker.rotate(_big_tracker())
    ours = [
        {"number": 150 + i, "state": "CLOSED", "body": text}
        for i, text in enumerate(tracker.archive_bodies(88, lines))
    ]
    calls: list[tuple[str, ...]] = []

    def gh(*args: str, retry: bool = True) -> str:
        calls.append(args)
        if args[:2] == ("issue", "list"):
            return json.dumps(ours)
        if args[:2] == ("issue", "create"):
            return f"https://github.com/owner/repo/issues/{300 + len(calls)}"
        return ""

    monkeypatch.setattr(collect, "gh", gh)
    collect.archive(88, lines)
    assert sum(c[:2] == ("issue", "create") for c in calls) == len(ours)


def test_a_failed_archive_still_lets_the_new_follow_ups_in(tmp_path: Path) -> None:
    # Archiving keeps failing: the merge's follow-ups are written all the same, the body
    # stays whole, and the run fails so the step's pipeline bug is filed.
    body = _big_tracker()
    proc, state = _main(tmp_path, drop=0, body=body, extra={"fail_archive": 99})
    assert proc.returncode != 0
    assert "issue create failed" in proc.stderr
    assert state["body"].startswith(body.rstrip())
    assert state["body"].endswith("- [ ] Retry the bank sync (from #20) <!-- item: 1801 -->\n")
    assert state["archives"] == []
