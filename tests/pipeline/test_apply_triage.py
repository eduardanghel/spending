"""apply-triage.py: checking a triage result and applying it to the tracker."""

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from tests.pipeline.flaky_gh import ERROR, make_flaky

SCRIPT = Path(__file__).resolve().parents[2] / "pipeline/scripts/apply-triage.py"

TRACKER = """Non-blocking follow-ups from merged PRs.

- [ ] Cache the FX table (from #12)
- [x] Rename helpers (from #14)
- [ ] Retry the bank sync (from #15)
- [ ] Log fewer fields (from #16)
"""


@pytest.fixture
def triage(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    monkeypatch.setenv("GITHUB_REPOSITORY", "owner/repo")
    spec = importlib.util.spec_from_file_location("apply_triage", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _item(n: int, decision: str, where: str = "", reason: str = "r") -> dict[str, Any]:
    return {"item": n, "decision": decision, "where": where, "reason": reason}


ISSUES = [{"title": "Cache FX rates", "body": "Why, what, criteria."}]


def test_unticked_numbers_count_every_checklist_line(triage: ModuleType) -> None:
    assert triage.unticked(TRACKER) == {
        1: "Cache the FX table (from #12)",
        3: "Retry the bank sync (from #15)",
        4: "Log fewer fields (from #16)",
    }


def test_tick_only_named_positions(triage: ModuleType) -> None:
    body = triage.tick(TRACKER, {1, 4})
    assert body == TRACKER.replace("- [ ] Cache", "- [x] Cache").replace("- [ ] Log", "- [x] Log")


def test_tick_survives_items_appended_after_read(triage: ModuleType) -> None:
    # A merge appended two items while triage ran: the numbers it was given still hold,
    # and the new items stay unticked for the next triage.
    grown = TRACKER + "- [ ] Page the old API (from #17)\n- [ ] Trim the logs (from #18)\n"
    body = triage.tick(grown, {1, 3})
    assert triage.unticked(body) == {
        4: "Log fewer fields (from #16)",
        5: "Page the old API (from #17)",
        6: "Trim the logs (from #18)",
    }
    assert body.replace("[x]", "[ ]") == grown.replace("[x]", "[ ]")


def test_tick_keeps_line_endings_and_text(triage: ModuleType) -> None:
    crlf = TRACKER.replace("\n", "\r\n")
    assert triage.tick(crlf, {3}) == crlf.replace("- [ ] Retry", "- [x] Retry")


def test_validate_accepts_a_full_result(triage: ModuleType) -> None:
    result = [
        _item(1, "promoted", "Cache FX rates"),
        _item(3, "covered", "#40"),
        _item(4, "dropped"),
    ]
    assert triage.validate({1, 3, 4}, result, ISSUES) == []


def test_validate_rejects_missing_item(triage: ModuleType) -> None:
    errors = triage.validate({1, 3, 4}, [_item(1, "promoted", "Cache FX rates")], ISSUES)
    assert any("3" in e and "4" in e for e in errors), errors


def test_validate_rejects_unknown_item(triage: ModuleType) -> None:
    result = [_item(n, "dropped") for n in (1, 2, 3, 4)]  # 2 is ticked already
    errors = triage.validate({1, 3, 4}, result, [])
    assert any("2" in e for e in errors), errors


def test_validate_rejects_an_item_decided_twice(triage: ModuleType) -> None:
    result = [_item(1, "dropped"), _item(1, "later")]
    assert triage.validate({1}, result, []) != []


def test_validate_rejects_more_than_five_issues(triage: ModuleType) -> None:
    issues = [{"title": f"Issue {i}", "body": "b"} for i in range(6)]
    result = [_item(1, "promoted", "Issue 0")]
    errors = triage.validate({1}, result, issues)
    assert any("5" in e for e in errors), errors


def test_validate_accepts_later(triage: ModuleType) -> None:
    assert triage.validate({1, 3}, [_item(1, "later"), _item(3, "later")], []) == []


def test_validate_rejects_promoted_to_no_new_issue(triage: ModuleType) -> None:
    errors = triage.validate({1}, [_item(1, "promoted", "Something else")], ISSUES)
    assert errors != []


def test_validate_rejects_an_unknown_decision(triage: ModuleType) -> None:
    assert triage.validate({1}, [_item(1, "folded")], []) != []


def test_validate_rejects_an_issue_without_title_or_body(triage: ModuleType) -> None:
    issues = [{"title": " ", "body": "b"}]
    assert triage.validate({1}, [_item(1, "promoted", " ")], issues) != []


def test_validate_rejects_two_issues_with_one_title(triage: ModuleType) -> None:
    issues = [{"title": "Same", "body": "b"}, {"title": "Same", "body": "c"}]
    assert triage.validate({1}, [_item(1, "promoted", "Same")], issues) != []


def test_clean_strips_mentions_and_hidden_markers(triage: ModuleType) -> None:
    text = "Ping @eduardanghel and @org/team, mail a@b.com. <!-- plan-key: M3-1 -->"
    out = triage.clean(text)
    assert "@eduardanghel" not in out
    assert "@org" not in out
    assert "a@b.com" in out
    assert "<!--" not in out


# --- main, against a fake gh -------------------------------------------------------------

FAKE_GH = r"""#!/usr/bin/env python3
import json, os, sys
args = sys.argv[1:]
state_path = os.environ["FAKE_STATE"]
with open(state_path) as f:
    state = json.load(f)
# Body files are read now, while they still exist.
logged = list(args)
for i, a in enumerate(args):
    if a == "--body-file":
        with open(args[i + 1]) as f:
            logged[i + 1] = "FILE:" + f.read()
state["calls"].append(logged)
out = ""
if args[:2] == ["issue", "view"]:
    bodies = state["bodies"]
    out = json.dumps({"body": bodies.pop(0) if len(bodies) > 1 else bodies[0]})
elif args[:2] == ["issue", "create"]:
    state["next"] += 1
    out = f"https://github.com/owner/repo/issues/{state['next']}"
elif args[:2] == ["issue", "list"]:
    out = json.dumps(state["existing"])
elif args[:2] == ["issue", "edit"]:
    if state["drop"] > 0:
        state["drop"] -= 1  # a concurrent write that lands over ours
    else:
        state["bodies"] = [logged[logged.index("--body-file") + 1].removeprefix("FILE:")]
with open(state_path, "w") as f:
    json.dump(state, f)
print(out)
"""


def _main(
    tmp_path: Path,
    result: dict[str, Any],
    bodies: list[str],
    items: str | None = None,
    existing: list[dict[str, Any]] | None = None,
    drop: int = 0,
    flaky: tuple[str, int] | None = None,
) -> tuple[subprocess.CompletedProcess[str], list[list[str]]]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "gh").write_text(FAKE_GH)
    (bin_dir / "gh").chmod(0o755)
    if flaky:
        make_flaky(bin_dir, *flaky)
    state = tmp_path / "state.json"
    state.write_text(
        json.dumps(
            {"calls": [], "bodies": bodies, "next": 100, "existing": existing or [], "drop": drop}
        )
    )
    res = tmp_path / "result.json"
    res.write_text(json.dumps(result))
    env = {
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "GITHUB_REPOSITORY": "owner/repo",
        "FAKE_STATE": str(state),
        "RETRY_SLEEP": "0",
        **({} if items is None else {"TRIAGE_ITEMS": items}),
    }
    proc = subprocess.run(
        [sys.executable, "-I", str(SCRIPT), str(res), "88", "https://run/1"],
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
    )
    return proc, json.loads(state.read_text())["calls"]


GOOD = {
    "status": "done",
    "summary": "s",
    "triage": [
        _item(1, "promoted", "Cache FX rates @eduardanghel"),
        _item(3, "dropped", reason="obsolete"),
        _item(4, "later", reason="needs M3"),
    ],
    "followups": [
        {
            "title": "Cache FX rates @eduardanghel",
            "body": "Why. cc @someone\n<!-- plan-key: M3-1 -->",
            "labels": ["priority", "eddie"],
            "milestone": "M3",
        }
    ],
}


def test_main_creates_issues_with_fixed_labels_and_no_mentions(tmp_path: Path) -> None:
    proc, calls = _main(tmp_path, GOOD, [TRACKER])
    assert proc.returncode == 0, proc.stderr
    creates = [c for c in calls if c[:2] == ["issue", "create"]]
    assert len(creates) == 1
    c = creates[0]
    labels = [c[i + 1] for i, a in enumerate(c) if a == "--label"]
    assert sorted(labels) == ["follow-up", "kind:chunk", "ready"]
    assert "--milestone" not in c
    flat = " ".join(c)
    assert "@" not in flat
    assert "<!-- plan-key" not in flat  # only the pipeline's own marker is a comment


def test_main_ticks_the_body_read_just_before_writing(tmp_path: Path) -> None:
    grown = TRACKER + "- [ ] Trim the logs (from #18)\n"
    proc, calls = _main(tmp_path, GOOD, [TRACKER, grown], items="1 3 4")
    assert proc.returncode == 0, proc.stderr
    edits = [c for c in calls if c[:2] == ["issue", "edit"]]
    assert len(edits) == 1
    body = edits[0][edits[0].index("--body-file") + 1].removeprefix("FILE:")
    assert "- [x] Cache the FX table" in body
    assert "- [x] Retry the bank sync" in body
    assert "- [ ] Log fewer fields" in body  # later stays unticked
    assert "- [ ] Trim the logs (from #18)" in body  # appended mid-run, kept


def test_main_ticks_the_right_items_after_the_tracker_was_rotated(tmp_path: Path) -> None:
    # The brief numbered the tracker before a merge archived its ticked lines. Item 2 is
    # gone from the live body, so 3 and 4 are no longer the 3rd and 4th lines: their
    # stamps keep the numbers.
    spec = importlib.util.spec_from_file_location("tracker", SCRIPT.with_name("tracker.py"))
    assert spec and spec.loader
    tracker = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(tracker)
    rotated, _ = tracker.rotate(TRACKER)
    assert "Rename helpers" not in rotated
    proc, calls = _main(tmp_path, GOOD, [TRACKER, rotated], items="1 3 4")
    assert proc.returncode == 0, proc.stderr
    edit = next(c for c in calls if c[:2] == ["issue", "edit"])
    body = edit[edit.index("--body-file") + 1].removeprefix("FILE:")
    assert tracker.unticked(body) == {4: "Log fewer fields (from #16)"}
    assert "- [x] Retry the bank sync (from #15) <!-- item: 3 -->" in body
    comment = next(c for c in calls if c[:2] == ["issue", "comment"])
    assert "| 3 | Retry the bank sync (from #15) | dropped |" in comment[-1]


def test_main_stamps_a_hand_typed_line_at_the_number_triage_used(tmp_path: Path) -> None:
    # After a rotation, a line typed in by hand numbers past every stamp, so a stamp added
    # before the next merge would move it. Triage stamps it at the number it decided on.
    rotated = (
        "Non-blocking follow-ups from merged PRs.\n\n"
        "- [ ] Cache the FX table (from #12) <!-- item: 1 -->\n"
        "<!-- tracker-last-item: 40 -->\n"
        "- [ ] Typed by hand\n"
        "- [ ] Typed by hand too\n"
    )
    result = {
        "status": "done",
        "summary": "s",
        "triage": [
            _item(1, "later", reason="needs M3"),
            _item(41, "dropped", reason="obsolete"),
            _item(42, "later", reason="needs M3"),
        ],
        "followups": [],
    }
    proc, calls = _main(tmp_path, result, [rotated], items="1 41 42")
    assert proc.returncode == 0, proc.stderr
    edit = [c for c in calls if c[:2] == ["issue", "edit"]][-1]
    body = edit[edit.index("--body-file") + 1].removeprefix("FILE:")
    assert "- [x] Typed by hand <!-- item: 41 -->\n" in body
    assert "- [ ] Typed by hand too <!-- item: 42 -->\n" in body
    assert "- [ ] Cache the FX table (from #12) <!-- item: 1 -->\n" in body


def test_main_validates_against_the_items_the_brief_gave(tmp_path: Path) -> None:
    # The brief gave items 1, 3 and 4; item 5 arrived mid-run and isn't the agent's to decide.
    grown = TRACKER + "- [ ] Trim the logs (from #18)\n"
    proc, _ = _main(tmp_path, GOOD, [grown], items="1 3 4")
    assert proc.returncode == 0, proc.stderr


def test_main_rejects_an_invalid_result_and_changes_nothing(tmp_path: Path) -> None:
    bad = {**GOOD, "triage": GOOD["triage"][:1]}
    proc, calls = _main(tmp_path, bad, [TRACKER])
    assert proc.returncode == 1
    assert not [c for c in calls if c[:2] in (["issue", "create"], ["issue", "edit"])]
    comments = [c for c in calls if c[:2] == ["issue", "comment"]]
    assert comments and comments[0][2] == "88"


def test_main_comments_the_triage_table(tmp_path: Path) -> None:
    proc, calls = _main(tmp_path, GOOD, [TRACKER])
    assert proc.returncode == 0, proc.stderr
    comment = [c for c in calls if c[:2] == ["issue", "comment"]][-1]
    text = comment[comment.index("--body-file") + 1]
    assert "| # | Follow-up | Decision | Where / why |" in text
    assert "#101" in text
    assert "@" not in text


def _edits(calls: list[list[str]]) -> list[str]:
    return [
        c[c.index("--body-file") + 1].removeprefix("FILE:")
        for c in calls
        if c[:2] == ["issue", "edit"]
    ]


def test_main_writes_again_when_its_ticks_were_lost(tmp_path: Path) -> None:
    proc, calls = _main(tmp_path, GOOD, [TRACKER], drop=1)
    assert proc.returncode == 0, proc.stderr
    edits = _edits(calls)
    assert len(edits) == 2
    assert edits[0] == edits[1]
    assert "- [x] Cache the FX table" in edits[1]


def test_main_fails_when_every_tick_is_lost(tmp_path: Path) -> None:
    proc, calls = _main(tmp_path, GOOD, [TRACKER], drop=9)
    assert proc.returncode != 0
    assert len(_edits(calls)) == 3


def test_main_marks_each_issue_with_the_items_it_covers(tmp_path: Path) -> None:
    proc, calls = _main(tmp_path, GOOD, [TRACKER])
    assert proc.returncode == 0, proc.stderr
    create = next(c for c in calls if c[:2] == ["issue", "create"])
    body = create[create.index("--body-file") + 1]
    assert body.rstrip().endswith("<!-- triage-item: 88#1 -->")
    assert body.count("<!--") == 1  # the agent's own comment was defused


def test_main_skips_items_that_already_have_an_issue(tmp_path: Path) -> None:
    # An earlier run created #77 for item 1, then failed before ticking it.
    existing = [{"number": 77, "body": "Why.\n<!-- triage-item: 88#1 -->"}]
    proc, calls = _main(tmp_path, GOOD, [TRACKER], existing=existing)
    assert proc.returncode == 0, proc.stderr
    assert not [c for c in calls if c[:2] == ["issue", "create"]]
    assert "- [x] Cache the FX table" in _edits(calls)[0]  # ticked before anything else
    comment = [c for c in calls if c[:2] == ["issue", "comment"]][-1]
    assert "#77" in comment[comment.index("--body-file") + 1]


def test_main_ignores_markers_for_another_tracker(tmp_path: Path) -> None:
    existing = [{"number": 77, "body": "<!-- triage-item: 12#1 -->"}]
    proc, calls = _main(tmp_path, GOOD, [TRACKER], existing=existing)
    assert proc.returncode == 0, proc.stderr
    assert [c for c in calls if c[:2] == ["issue", "create"]]


def test_main_with_no_items_given_accepts_no_decisions(tmp_path: Path) -> None:
    # TRIAGE_ITEMS set but empty: the brief gave nothing, so decisions name unknown items.
    proc, calls = _main(tmp_path, GOOD, [TRACKER], items="")
    assert proc.returncode == 1
    assert not [c for c in calls if c[:2] == ["issue", "create"]]


def test_validate_rejects_an_issue_no_item_is_promoted_to(triage: ModuleType) -> None:
    issues = [*ISSUES, {"title": "Orphan", "body": "b"}]
    result = [_item(1, "promoted", "Cache FX rates")]
    errors = triage.validate({1}, result, issues)
    assert any("Orphan" in e for e in errors), errors


def test_validate_rejects_depending_on_the_tracker(triage: ModuleType) -> None:
    issues = [{"title": "Cache FX rates", "body": "Why.\n\nDepends on: #40, #88"}]
    result = [_item(1, "promoted", "Cache FX rates")]
    assert triage.validate({1}, result, issues, 88) != []
    assert triage.validate({1}, result, [{**issues[0], "body": "Depends on: #40, #880"}], 88) == []


def test_cell_escapes_pipes_newlines_and_mentions(triage: ModuleType) -> None:
    assert triage._cell("a | b\nc @x <!-- y -->") == "a \\| b c x &lt;!-- y -->"


def test_a_rejected_result_ticks_nothing_even_on_a_retry(tmp_path: Path) -> None:
    # The rejection comment says nothing was changed, so the retry's pre-tick waits for a
    # valid result.
    existing = [{"number": 77, "body": "Why.\n<!-- triage-item: 88#1 -->"}]
    bad = {**GOOD, "triage": GOOD["triage"][:1]}
    proc, calls = _main(tmp_path, bad, [TRACKER], existing=existing)
    assert proc.returncode == 1
    assert _edits(calls) == []


# --- the triage-later marker ------------------------------------------------------------


def test_marker_reads_the_newest_one(triage: ModuleType) -> None:
    body = TRACKER + "<!-- triage-later: 1 at: 100 -->\n<!-- triage-later: 3,4 at: 200 -->\n"
    assert triage.later_marker(body) == ({3, 4}, 200)
    assert triage.later_marker(TRACKER) == (set(), None)


def test_marker_replaces_the_old_one_and_is_stable(triage: ModuleType) -> None:
    once = triage.with_marker(TRACKER + "<!-- triage-later: 1 at: 100 -->\n", {4, 3}, 300)
    assert once.count("triage-later") == 1
    assert once.endswith("<!-- triage-later: 3,4 at: 300 -->\n")
    assert triage.with_marker(once, {3, 4}, 300) == once
    assert triage.with_marker(TRACKER, set(), 5).endswith("<!-- triage-later:  at: 5 -->\n")


def test_main_writes_the_later_items_and_the_time(tmp_path: Path) -> None:
    proc, calls = _main(tmp_path, GOOD, [TRACKER])
    assert proc.returncode == 0, proc.stderr
    body = _edits(calls)[-1]
    assert triage_later(body)[0] == {4}
    assert triage_later(body)[1] is not None


def test_main_keeps_earlier_later_items_it_wasnt_given(tmp_path: Path) -> None:
    # Item 4 was left for later by the last triage and wasn't offered this time. Item 3 was
    # later too, and this run dropped it, so only 4 and this run's own later items remain.
    body = TRACKER + "- [ ] Trim the logs (from #18)\n<!-- triage-later: 3,4 at: 100 -->\n"
    result = {
        **GOOD,
        "triage": [
            _item(1, "promoted", "Cache FX rates @eduardanghel"),
            _item(3, "dropped"),
            _item(5, "later"),
        ],
    }
    proc, calls = _main(tmp_path, result, [body], items="1 3 5")
    assert proc.returncode == 0, proc.stderr
    later, at = triage_later(_edits(calls)[-1])
    assert later == {4, 5}
    assert at is not None and at > 100


def test_marker_is_written_even_when_nothing_is_ticked(tmp_path: Path) -> None:
    # Every item left for later: no ticks, but the marker still records the triage, or the
    # orchestrator would start the same triage again at once.
    result = {"status": "done", "summary": "s", "triage": [_item(n, "later") for n in (1, 3, 4)]}
    proc, calls = _main(tmp_path, {**result, "followups": []}, [TRACKER])
    assert proc.returncode == 0, proc.stderr
    assert triage_later(_edits(calls)[-1])[0] == {1, 3, 4}


def triage_later(body: str) -> tuple[set[int], int | None]:
    import re

    found = re.findall(r"<!-- triage-later: ([0-9,]*) at: ([0-9]+) -->", body)
    assert found, body
    items, at = found[-1]
    return {int(n) for n in items.split(",") if n}, int(at)


def test_main_retries_a_call_that_fails_for_a_moment(tmp_path: Path) -> None:
    proc, calls = _main(tmp_path, GOOD, [TRACKER], flaky=("issue view", 1))
    assert proc.returncode == 0, proc.stderr
    assert ERROR in proc.stderr  # the failure that was retried is still reported
    assert len([c for c in calls if c[:2] == ["issue", "create"]]) == 1


def test_main_reports_what_gh_said_when_a_call_keeps_failing(tmp_path: Path) -> None:
    proc, calls = _main(tmp_path, GOOD, [TRACKER], flaky=("issue view", 99))
    assert proc.returncode != 0
    assert f"apply-triage: gh issue view failed: {ERROR}" in proc.stderr
    assert not [c for c in calls if c[:2] == ["issue", "create"]]


def test_main_does_not_repeat_a_create_that_failed(tmp_path: Path) -> None:
    # The create may have landed anyway, so a retry could open a second issue. A rerun of
    # the whole step finds the first one by its markers instead.
    proc, _ = _main(tmp_path, GOOD, [TRACKER], flaky=("issue create", 99))
    assert proc.returncode != 0
    assert proc.stderr.count(ERROR) == 2  # one failed try, then the exit message
    assert (tmp_path / "bin" / "gh-failures-left").read_text() == "98"
