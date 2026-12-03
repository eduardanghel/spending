"""agent-report.sh: acts on the result file and on the brief's markers passed as env.

agent.yml's publish job hands the agent's result over as a file (RESULT_FILE), because it can
be too big for an env var, and passes the brief's markers as env, because the agent can
rewrite anything under .agent/. A fake gh records each call and answers from env vars.
"""

import json
import os
import re
import shutil
import subprocess
import time
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "pipeline" / "scripts" / "agent-report.sh"
SHA = "a" * 40
NEW_HEAD = "b" * 40

# Each call is written as its arguments separated by \x1f, and calls by \x1e.
FAKE_GH = r"""#!/usr/bin/env bash
EMPTY_LABELS='{"labels":[]}'
# A --body-file is logged as the text it holds: the script removes the file when it exits.
logged=(); prev=""
for a in "$@"; do
  if [ "$prev" = --body-file ]; then logged+=("$(cat "$a")"); else logged+=("$a"); fi
  prev="$a"
done
{ printf '%s\x1f' "${logged[@]}"; printf '\x1e'; } >> "$FAKE_LOG"
# FAKE_BODY_FILE holds an issue body that "issue view" serves and "issue edit --body-file" writes.
if [ -n "${FAKE_BODY_FILE:-}" ]; then
  case "$*" in
    "issue view"*"--json body"*) jq -n --rawfile b "$FAKE_BODY_FILE" '{body: $b}'; exit 0 ;;
    "issue edit"*"--body-file"*)
      prev=""
      for a in "$@"; do [ "$prev" = --body-file ] && cp "$a" "$FAKE_BODY_FILE"; prev="$a"; done
      exit 0 ;;
  esac
fi
case "$*" in
  "api repos/"*"/branches/"*"--silent"*) ;;
  "api repos/"*"/branches/"*) echo "${FAKE_HEAD:-}" ;;
  "issue view"*) echo "${FAKE_VIEW:-$EMPTY_LABELS}" ;;
  "pr view"*) echo "${FAKE_PR_VIEW:-$EMPTY_LABELS}" ;;
  "api rate_limit"*) echo "${FAKE_RATE:-}" ;;
  "issue list"*|"issue create"*|"label create"*) ;;
  "pr list"*) ;;
  "pr create"*|"pr edit"*|"pr comment"*|"issue edit"*|"issue comment"*|"workflow run"*|"api"*) ;;
  "issue close"*) ;;
  *) echo "unexpected gh call: $*" >&2; exit 2 ;;
esac
"""


# GNU `date -u -d @N +FMT` works on the runners but not on macOS: turn it into `date -r N`.
FAKE_DATE = r"""#!/usr/bin/env bash
for a in "$@"; do
  if [ "$a" = -d ] && [ "$(uname)" = Darwin ]; then
    args=(); skip=0
    for b in "$@"; do
      if [ "$skip" = 1 ]; then args+=(-r "${b#@}"); skip=0
      elif [ "$b" = -d ]; then skip=1
      else args+=("$b"); fi
    done
    exec /bin/date "${args[@]}"
  fi
done
exec "$(PATH=${PATH#*:} command -v date)" "$@"
"""


def _run(tmp_path: Path, **env: str) -> tuple[subprocess.CompletedProcess[str], list[list[str]]]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "gh").write_text(FAKE_GH)
    (bin_dir / "gh").chmod(0o755)
    (bin_dir / "date").write_text(FAKE_DATE)
    (bin_dir / "date").chmod(0o755)
    log = tmp_path / "calls.log"
    log.touch()
    result = subprocess.run(
        ["bash", str(SCRIPT)],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=60,
        env={
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "GITHUB_REPOSITORY": "o/r",
            "RUN_URL": "https://github.com/o/r/actions/runs/1",
            "OWNER": "owner",
            "FAKE_LOG": str(log),
            "SHA": SHA,
            "OUTCOME": "success",
            **env,
        },
    )
    calls = [c.split("\x1f")[:-1] for c in log.read_text().split("\x1e") if c]
    return result, calls


def _result_file(tmp_path: Path, result: dict[str, str]) -> str:
    path = tmp_path / "result.json"
    path.write_text(json.dumps(result))
    return str(path)


def _body(call: list[str]) -> str:
    assert "--body" not in call, call[:2]
    return call[call.index("--body-file") + 1]


def test_build_done_from_result_file_opens_the_pr(tmp_path: Path) -> None:
    result_file = _result_file(
        tmp_path, {"status": "done", "title": "Add the ledger", "summary": "It adds the ledger."}
    )
    result, calls = _run(
        tmp_path, MODE="build", NUMBER="42", BRANCH="claude/issue-42", RESULT_FILE=result_file
    )
    assert result.returncode == 0, result.stderr
    creates = [c for c in calls if c[:2] == ["pr", "create"]]
    assert len(creates) == 1
    assert creates[0][creates[0].index("--title") + 1] == "Add the ledger"
    assert _body(creates[0]).startswith("It adds the ledger.")
    assert ["workflow", "run", "ci.yml", "-R", "o/r", "--ref", "claude/issue-42"] in calls


ATTEMPTS = json.dumps({"labels": [{"name": "bug"}, {"name": "attempt-1"}, {"name": "attempt-2"}]})


def _cleared(calls: list[list[str]]) -> list[str]:
    """The attempt-N labels the report took off the issue."""
    out = []
    for c in calls:
        if c[:2] == ["issue", "edit"]:
            out += [c[i + 1] for i, a in enumerate(c) if a == "--remove-label"]
    return [lb for lb in out if lb.startswith("attempt-")]


def test_a_build_that_opened_a_pr_gives_back_its_attempts(tmp_path: Path) -> None:
    # The attempt cap counts builds that ended without a result. One that opened a PR did
    # its job, so a later build of the same issue (its verify failed) starts from zero.
    result_file = _result_file(tmp_path, {"status": "done", "title": "t", "summary": "s"})
    result, calls = _run(
        tmp_path,
        MODE="build",
        NUMBER="42",
        BRANCH="claude/issue-42",
        RESULT_FILE=result_file,
        FAKE_VIEW=ATTEMPTS,
    )
    assert result.returncode == 0, result.stderr
    assert sorted(_cleared(calls)) == ["attempt-1", "attempt-2"]


def test_a_build_with_no_change_gives_back_its_attempts(tmp_path: Path) -> None:
    result, calls = _run(
        tmp_path,
        MODE="build",
        NUMBER="42",
        BRANCH="claude/issue-42",
        RESULT=json.dumps({"status": "no_change", "summary": "Nothing to fix."}),
        FAKE_VIEW=ATTEMPTS,
    )
    assert result.returncode == 0, result.stderr
    assert sorted(_cleared(calls)) == ["attempt-1", "attempt-2"]


def test_an_incomplete_build_keeps_its_attempts(tmp_path: Path) -> None:
    # Partial progress still counts, or a build that never finishes would never be capped.
    result, calls = _run(
        tmp_path,
        MODE="build",
        NUMBER="42",
        BRANCH="claude/issue-42",
        RESULT=json.dumps({"status": "incomplete", "summary": "Half done."}),
        FAKE_VIEW=ATTEMPTS,
    )
    assert result.returncode == 0, result.stderr
    assert _cleared(calls) == []


def _vfails(*n: int) -> str:
    names = ["verifying", "bug", *[f"vfail-{i}" for i in n]]
    return json.dumps({"labels": [{"name": x} for x in names]})


def _labels_changed(calls: list[list[str]], flag: str) -> list[str]:
    out = []
    for c in calls:
        if c[:2] == ["issue", "edit"]:
            out += [c[i + 1] for i, a in enumerate(c) if a == flag]
    return out


def _verify_fail(
    tmp_path: Path, view: str
) -> tuple[subprocess.CompletedProcess[str], list[list[str]]]:
    return _run(
        tmp_path,
        MODE="verify",
        NUMBER="42",
        RESULT=json.dumps({"status": "fail", "summary": "The total is wrong."}),
        FAKE_VIEW=view,
    )


def test_a_failed_verify_is_counted_and_rebuilt(tmp_path: Path) -> None:
    result, calls = _verify_fail(tmp_path, _vfails(1))
    assert result.returncode == 0, result.stderr
    added = _labels_changed(calls, "--add-label")
    assert "vfail-2" in added and "ready" in added
    assert "needs-human" not in added


def test_the_third_failed_verify_asks_eddie(tmp_path: Path) -> None:
    # Builds that open a PR or find nothing to change give back their attempts, so only
    # this count stops verify-fail -> build -> verify-fail from going round for ever.
    result, calls = _verify_fail(tmp_path, _vfails(1, 2))
    assert result.returncode == 0, result.stderr
    added = _labels_changed(calls, "--add-label")
    assert "vfail-3" in added and "needs-human" in added
    comments = [c for c in calls if c[:2] == ["issue", "comment"]]
    assert any(_body(c).startswith("@owner") and "3 times" in _body(c) for c in comments)

    # It keeps asking on every later failure, until a verify passes.
    (tmp_path / "b").mkdir()
    result, calls = _verify_fail(tmp_path / "b", _vfails(1, 2, 3))
    assert result.returncode == 0, result.stderr
    assert "needs-human" in _labels_changed(calls, "--add-label")


def test_builds_keep_the_verify_fail_count(tmp_path: Path) -> None:
    # Both cycles: a build that finds nothing to change, and one that opens another PR.
    for status, extra in (("no_change", {}), ("done", {"title": "t"})):
        (tmp_path / status).mkdir()
        result, calls = _run(
            tmp_path / status,
            MODE="build",
            NUMBER="42",
            BRANCH="claude/issue-42",
            RESULT=json.dumps({"status": status, "summary": "s", **extra}),
            FAKE_VIEW=_vfails(1, 2),
        )
        assert result.returncode == 0, result.stderr
        assert not [
            lb for lb in _labels_changed(calls, "--remove-label") if lb.startswith("vfail-")
        ]


def test_a_passed_verify_clears_the_count(tmp_path: Path) -> None:
    result, calls = _run(
        tmp_path,
        MODE="verify",
        NUMBER="42",
        RESULT=json.dumps({"status": "pass", "summary": "ok"}),
        FAKE_VIEW=_vfails(1, 2),
    )
    assert result.returncode == 0, result.stderr
    assert {"vfail-1", "vfail-2"} <= set(_labels_changed(calls, "--remove-label"))


def _rate(left: int, reset_in: int) -> str:
    reset = int(time.time()) + reset_in
    bucket = {"limit": 1000, "remaining": left, "reset": reset}
    return json.dumps({"resources": {"core": bucket, "graphql": {**bucket, "remaining": 900}}})


def test_review_with_no_api_budget_left_gives_its_try_back(tmp_path: Path) -> None:
    # The budget won't reset before the publish job times out. Reporting part-way would
    # count a failed try (three pause every review), so the verdict is dropped, the try is
    # given back, and the PR is simply reviewed again later.
    result, calls = _run(
        tmp_path,
        MODE="review",
        NUMBER="20",
        RESULT=json.dumps({"status": "approve", "summary": "fine"}),
        FAKE_RATE=_rate(12, 3000),
        FAKE_PR_VIEW=json.dumps({"labels": [{"name": "agent-pr"}, {"name": "try-2"}]}),
    )
    assert result.returncode == 0, result.stderr
    assert ["pr", "edit", "20", "-R", "o/r", "--remove-label", "try-2"] in calls
    assert not [c for c in calls if c[:2] == ["api", "repos/o/r/statuses/" + SHA]]
    assert not [c for c in calls if c[:2] == ["pr", "comment"]]
    assert "result is dropped" in result.stdout


def test_build_with_no_api_budget_left_runs_again_later(tmp_path: Path) -> None:
    result, calls = _run(
        tmp_path,
        MODE="build",
        NUMBER="42",
        BRANCH="claude/issue-42",
        RESULT=json.dumps({"status": "done", "title": "t", "summary": "s"}),
        FAKE_RATE=_rate(0, 3000),
    )
    assert result.returncode == 0, result.stderr
    edits = [c for c in calls if c[:2] == ["issue", "edit"]]
    assert edits and "in-progress" in edits[0]
    assert not [c for c in calls if c[:2] in (["pr", "create"], ["workflow", "run"])]


def test_report_waits_for_a_budget_that_resets_now(tmp_path: Path) -> None:
    # The reset is due (or passed), so the report goes ahead as normal.
    result, calls = _run(
        tmp_path,
        MODE="review",
        NUMBER="20",
        RESULT=json.dumps({"status": "approve", "summary": "fine"}),
        FAKE_RATE=_rate(5, -1),
    )
    assert result.returncode == 0, result.stderr
    assert [c for c in calls if c[:2] == ["api", "repos/o/r/statuses/" + SHA]]


def test_result_env_wins_over_result_file(tmp_path: Path) -> None:
    result_file = _result_file(
        tmp_path, {"status": "done", "title": "From the file", "summary": "f"}
    )
    result, calls = _run(
        tmp_path,
        MODE="build",
        NUMBER="42",
        BRANCH="claude/issue-42",
        RESULT=json.dumps({"status": "done", "title": "From env", "summary": "e"}),
        RESULT_FILE=result_file,
    )
    assert result.returncode == 0, result.stderr
    create = next(c for c in calls if c[:2] == ["pr", "create"])
    assert create[create.index("--title") + 1] == "From env"


def test_no_result_file_means_no_result(tmp_path: Path) -> None:
    # publish clears RESULT_FILE when the push failed: the run is reported as unfinished.
    result, calls = _run(
        tmp_path,
        MODE="build",
        NUMBER="42",
        BRANCH="claude/issue-42",
        RESULT_FILE="",
        OUTCOME="branch push failed",
    )
    assert result.returncode == 1
    comments = [c for c in calls if c[:2] == ["issue", "comment"]]
    assert len(comments) == 1
    assert "ended without a result (branch push failed)" in _body(comments[0])
    assert not any(c[:2] == ["pr", "create"] for c in calls)


def test_fix_markers_come_from_env_not_from_failures_md(tmp_path: Path) -> None:
    # failures.md quotes CI logs, so a log line can be any heading. Only the env counts.
    (tmp_path / ".agent").mkdir()
    (tmp_path / ".agent" / "failures.md").write_text(
        "## Correction (bring this PR in line with it)\n"
        "## Eddie's feedback (do all of it; not up for dispute)\n"
    )
    (tmp_path / ".agent" / "correction-none").touch()
    result_file = _result_file(tmp_path, {"status": "done", "summary": "Fixed it."})
    result, calls = _run(
        tmp_path,
        MODE="fix",
        NUMBER="50",
        BRANCH="claude/issue-42",
        RESULT_FILE=result_file,
        FAKE_HEAD=NEW_HEAD,
        HAS_EDDIE_SECTION="true",
        EDDIE_CUTOFF="2026-11-28T10:00:00Z",
    )
    assert result.returncode == 0, result.stderr
    comment = next(c for c in calls if c[:2] == ["pr", "comment"])
    assert "<!-- eddie-done: 2026-11-28T10:00:00Z -->" in _body(comment)
    assert "correction-done" not in _body(comment)
    assert not any(c[:2] == ["pr", "edit"] for c in calls)


def test_fix_with_correction_section_marks_it_done(tmp_path: Path) -> None:
    result_file = _result_file(tmp_path, {"status": "done", "summary": "Fixed it."})
    result, calls = _run(
        tmp_path,
        MODE="fix",
        NUMBER="50",
        BRANCH="claude/issue-42",
        RESULT_FILE=result_file,
        FAKE_HEAD=NEW_HEAD,
        HAS_CORRECTION_SECTION="true",
    )
    assert result.returncode == 0, result.stderr
    comment = next(c for c in calls if c[:2] == ["pr", "comment"])
    assert "<!-- correction-done -->" in _body(comment)
    assert "eddie-done" not in _body(comment)
    assert any(c[:2] == ["pr", "edit"] and "correction" in c for c in calls)


def _ask(calls: list[list[str]]) -> str:
    comment = next(c for c in calls if c[:2] == ["issue", "comment"])
    return _body(comment)


def test_blocked_with_empty_question_sends_the_summary(tmp_path: Path) -> None:
    # #20: the agent explained everything in `summary` and left `question` empty, so
    # Eddie got a bare "Blocked on something only you can do".
    result_file = _result_file(
        tmp_path,
        {"status": "blocked", "summary": "The staging key holds write scopes.", "question": ""},
    )
    result, calls = _run(
        tmp_path, MODE="build", NUMBER="20", BRANCH="claude/issue-20", RESULT_FILE=result_file
    )
    assert result.returncode == 0, result.stderr
    assert "The staging key holds write scopes." in _ask(calls)
    assert ["issue", "edit", "20", "-R", "o/r", "--add-label", "needs-human"] in calls


def test_blocked_with_a_question_sends_the_question(tmp_path: Path) -> None:
    result_file = _result_file(
        tmp_path,
        {"status": "blocked", "summary": "Long report.", "question": "Can you add the key?"},
    )
    result, calls = _run(
        tmp_path, MODE="build", NUMBER="20", BRANCH="claude/issue-20", RESULT_FILE=result_file
    )
    assert result.returncode == 0, result.stderr
    body = _ask(calls)
    assert "Can you add the key?" in body
    assert "Long report." not in body


def test_human_done_comments_clears_needs_human_and_closes(tmp_path: Path) -> None:
    result_file = _result_file(tmp_path, {"status": "done", "summary": "Step 1: you said so."})
    result, calls = _run(tmp_path, MODE="human", NUMBER="89", RESULT_FILE=result_file)
    assert result.returncode == 0, result.stderr
    comment = next(c for c in calls if c[:2] == ["issue", "comment"])
    assert "Step 1: you said so." in _body(comment)
    edit = next(c for c in calls if c[:2] == ["issue", "edit"] and "needs-human" in c)
    assert edit[edit.index("--remove-label") + 1] == "needs-human"
    close = next(c for c in calls if c[:2] == ["issue", "close"])
    assert close[close.index("--reason") + 1] == "completed"
    assert calls.index(comment) < calls.index(edit) < calls.index(close)


def test_human_incomplete_mentions_eddie_and_keeps_the_issue_open(tmp_path: Path) -> None:
    result_file = _result_file(
        tmp_path, {"status": "incomplete", "summary": "Still missing: the key.", "question": " "}
    )
    result, calls = _run(tmp_path, MODE="human", NUMBER="89", RESULT_FILE=result_file)
    assert result.returncode == 0, result.stderr
    comments = [c for c in calls if c[:2] == ["issue", "comment"]]
    assert len(comments) == 1
    assert _body(comments[0]).startswith("@owner")
    assert "Still missing: the key." in _body(comments[0])
    assert not any(c[:2] == ["issue", "close"] for c in calls)
    assert not any("needs-human" in c for c in calls if c[:2] == ["issue", "edit"])


def test_human_run_without_a_result_gives_the_reply_back(tmp_path: Path) -> None:
    result, calls = _run(tmp_path, MODE="human", NUMBER="89", RESULT_FILE="", OUTCOME="failure")
    assert result.returncode == 1
    edits = [c for c in calls if c[:2] == ["issue", "edit"]]
    assert any("--add-label" in c and "human-reply" in c for c in edits)
    comment = next(c for c in calls if c[:2] == ["issue", "comment"])
    assert "orchestrator will retry" not in _body(comment)
    assert "unread" in _body(comment)


def test_human_run_stopped_by_the_usage_limit_gives_back_reply_and_try(tmp_path: Path) -> None:
    execution = tmp_path / "execution.json"
    execution.write_text(json.dumps([{"result": "Claude usage limit reached|1900000000"}]))
    result, calls = _run(
        tmp_path,
        MODE="human",
        NUMBER="89",
        RESULT_FILE="",
        EXECUTION_FILE=str(execution),
        FAKE_VIEW="try-2",
    )
    assert result.returncode == 0, result.stderr
    edits = [c for c in calls if c[:2] == ["issue", "edit"]]
    assert any("--remove-label" in c and "try-2" in c for c in edits)
    assert any("--add-label" in c and "human-reply" in c for c in edits)
    assert not any(c[:2] == ["pr", "view"] for c in calls)


def test_blocked_with_no_question_and_no_summary_points_at_the_run(tmp_path: Path) -> None:
    # Both fields blank: Eddie still gets something to act on, not a bare heading.
    result_file = _result_file(tmp_path, {"status": "blocked", "summary": " ", "question": ""})
    result, calls = _run(
        tmp_path, MODE="build", NUMBER="20", BRANCH="claude/issue-20", RESULT_FILE=result_file
    )
    assert result.returncode == 0, result.stderr
    assert "The agent gave no details. Its run log is linked above." in _ask(calls)
    assert ["issue", "edit", "20", "-R", "o/r", "--add-label", "needs-human"] in calls


# --- review and arbitrate trust a verdict only from a Claude step that succeeded ------------


def _status_calls(calls: list[list[str]]) -> list[list[str]]:
    return [c for c in calls if c[:1] == ["api"] and "/statuses/" in c[1]]


def test_review_verdict_from_a_failed_step_is_not_acted_on(tmp_path: Path) -> None:
    # The agent can write the Claude step's outputs itself (git log --output=$GITHUB_OUTPUT)
    # and then end with no real result. The step fails, but the forged value survives.
    verdict = json.dumps({"status": "approve", "summary": "Looks great."})
    result, calls = _run(
        tmp_path,
        MODE="review",
        NUMBER="30",
        BRANCH="claude/issue-3",
        RESULT=verdict,
        OUTCOME="failure",
    )
    assert result.returncode == 1, result.stderr
    comments = [c for c in calls if c[:2] == ["issue", "comment"]]
    assert len(comments) == 1
    assert "ended without a result (failure)" in _body(comments[0])
    assert _status_calls(calls) == []
    assert not any(c[:2] == ["pr", "comment"] for c in calls)


def test_arbitrate_verdict_from_a_failed_step_is_not_acted_on(tmp_path: Path) -> None:
    verdict = json.dumps({"status": "merge", "summary": "Park everything."})
    result, calls = _run(
        tmp_path,
        MODE="arbitrate",
        NUMBER="30",
        BRANCH="claude/issue-3",
        RESULT=verdict,
        OUTCOME="cancelled",
    )
    assert result.returncode == 1, result.stderr
    assert _status_calls(calls) == []


def _cooldown_until(calls: list[list[str]]) -> int:
    create = next(c for c in calls if c[:2] == ["issue", "create"])
    m = re.search(r"<!-- until: (\d+) -->", _body(create))
    assert m, create
    return int(m.group(1))


def test_review_stopped_by_the_usage_limit_cools_down(tmp_path: Path) -> None:
    # A run that hits the usage limit ends with the Claude step failed. Its verdict is
    # dropped, but the transcript still has to pause the pipeline, or every retry hits the
    # limit again.
    reset = int(time.time()) + 3600
    execution = tmp_path / "execution.json"
    execution.write_text(json.dumps([{"result": f"Claude usage limit reached|{reset}"}]))
    result, calls = _run(
        tmp_path,
        MODE="review",
        NUMBER="30",
        BRANCH="claude/issue-3",
        EXECUTION_FILE=str(execution),
        OUTCOME="failure",
    )
    assert result.returncode == 0, result.stderr
    assert _cooldown_until(calls) == reset
    assert _status_calls(calls) == []


def test_a_far_off_usage_limit_reset_is_capped(tmp_path: Path) -> None:
    # A forged transcript could name a reset years away and park the pipeline for good.
    execution = tmp_path / "execution.json"
    execution.write_text(json.dumps([{"result": "Claude usage limit reached|4000000000"}]))
    before = int(time.time())
    result, calls = _run(
        tmp_path,
        MODE="review",
        NUMBER="30",
        BRANCH="claude/issue-3",
        EXECUTION_FILE=str(execution),
        OUTCOME="failure",
    )
    assert result.returncode == 0, result.stderr
    until = _cooldown_until(calls)
    assert before + 6 * 3600 <= until <= int(time.time()) + 6 * 3600


def test_review_verdict_from_a_successful_step_sets_the_status(tmp_path: Path) -> None:
    verdict = json.dumps({"status": "approve", "summary": "Looks great."})
    result, calls = _run(
        tmp_path, MODE="review", NUMBER="30", BRANCH="claude/issue-3", RESULT=verdict
    )
    assert result.returncode == 0, result.stderr
    assert any("context=agent-review" in c for c in _status_calls(calls))


# --- triage ------------------------------------------------------------------------------

TRACKER_BODY = "Intro\n\n- [ ] One (from #1)\n- [ ] Two (from #2)\n"


def _tracker_file(tmp_path: Path) -> str:
    path = tmp_path / "tracker.md"
    path.write_text(TRACKER_BODY)
    return str(path)


def _triage(n: int, decision: str) -> dict[str, object]:
    return {"item": n, "decision": decision, "where": "", "reason": "not worth it"}


def test_triage_done_applies_the_result_to_the_tracker(tmp_path: Path) -> None:
    result_file = tmp_path / "result.json"
    result_file.write_text(
        json.dumps(
            {
                "status": "done",
                "summary": "s",
                "triage": [_triage(1, "dropped"), _triage(2, "later")],
            }
        )
    )
    result, calls = _run(
        tmp_path,
        MODE="triage",
        NUMBER="88",
        BRANCH="staging",
        RESULT_FILE=str(result_file),
        TRIAGE_ITEMS="1 2",
        FAKE_BODY_FILE=_tracker_file(tmp_path),
    )
    assert result.returncode == 0, result.stderr
    assert any(c[:3] == ["issue", "edit", "88"] and "--body-file" in c for c in calls)
    assert "- [x] One (from #1)\n- [ ] Two" in (tmp_path / "tracker.md").read_text()
    assert any(c[:3] == ["issue", "comment", "88"] for c in calls)


def test_triage_result_missing_an_item_fails_the_run(tmp_path: Path) -> None:
    result_file = tmp_path / "result.json"
    result_file.write_text(
        json.dumps({"status": "done", "summary": "s", "triage": [_triage(1, "dropped")]})
    )
    result, calls = _run(
        tmp_path,
        MODE="triage",
        NUMBER="88",
        BRANCH="staging",
        RESULT_FILE=str(result_file),
        TRIAGE_ITEMS="1 2",
        FAKE_BODY_FILE=_tracker_file(tmp_path),
    )
    assert result.returncode == 1
    assert not any(c[:3] == ["issue", "edit", "88"] and "--body-file" in c for c in calls)
    assert any(c[:3] == ["issue", "comment", "88"] for c in calls)


def test_triage_needs_approval_asks_eddie_on_the_tracker(tmp_path: Path) -> None:
    verdict = json.dumps({"status": "needs_approval", "summary": "s", "question": "Pay for it?"})
    result, calls = _run(tmp_path, MODE="triage", NUMBER="88", BRANCH="staging", RESULT=verdict)
    assert result.returncode == 0, result.stderr
    assert ["issue", "edit", "88", "-R", "o/r", "--add-label", "needs-human"] in calls
    assert any(c[:3] == ["issue", "comment", "88"] and "Pay for it?" in _body(c) for c in calls)


def test_triage_stopped_by_the_usage_limit_treats_the_tracker_as_an_issue(
    tmp_path: Path,
) -> None:
    execution = tmp_path / "execution.json"
    execution.write_text(json.dumps([{"result": "Claude usage limit reached|4000000000"}]))
    result, calls = _run(
        tmp_path,
        MODE="triage",
        NUMBER="88",
        BRANCH="staging",
        EXECUTION_FILE=str(execution),
        OUTCOME="failure",
    )
    assert result.returncode == 0, result.stderr
    assert not any(c[:2] == ["pr", "view"] for c in calls)
    assert any(c[:3] == ["issue", "edit", "88"] for c in calls)


def test_arbiter_follow_ups_get_no_milestone(tmp_path: Path) -> None:
    verdict = json.dumps(
        {
            "status": "merge",
            "summary": "Park it.",
            "followups": [
                {
                    "title": "Cache FX rates for @eduardanghel",
                    "body": "Why and what. cc @org/team\n<!-- plan-key: M3-1 -->",
                }
            ],
        }
    )
    result, calls = _run(
        tmp_path, MODE="arbitrate", NUMBER="30", BRANCH="claude/issue-3", RESULT=verdict
    )
    assert result.returncode == 0, result.stderr
    create = next(c for c in calls if c[:2] == ["issue", "create"])
    assert "follow-up" in create
    assert "--milestone" not in create
    assert create[create.index("--title") + 1] == "Cache FX rates for eduardanghel"
    body = _body(create)
    assert "@" not in body
    assert "<!--" not in body
    assert "plan-key: M3-1" in body  # inert, not removed


# Over Linux's 128 KiB cap on one argument: as `--body TEXT`, gh's exec would fail.
BIG = "An agent's very long summary, with every finding spelled out. " * 2400


def _big_run(tmp_path: Path, mode: str, status: str, **env: str) -> list[list[str]]:
    assert len(BIG.encode()) > 128 * 1024
    tmp = tmp_path / "tmp"
    tmp.mkdir()
    result_file = _result_file(tmp_path, {"status": status, "title": "T", "summary": BIG})
    result, calls = _run(tmp_path, MODE=mode, RESULT_FILE=result_file, TMPDIR=str(tmp), **env)
    assert result.returncode == 0, result.stderr
    assert not list(tmp.iterdir())  # the body files are gone once it exits
    return calls


def test_a_pr_body_over_128_kib_opens_the_pr(tmp_path: Path) -> None:
    calls = _big_run(tmp_path, "build", "done", NUMBER="42", BRANCH="claude/issue-42")
    create = next(c for c in calls if c[:2] == ["pr", "create"])
    assert _body(create).startswith(BIG.rstrip())


def test_a_review_over_128_kib_is_commented(tmp_path: Path) -> None:
    calls = _big_run(tmp_path, "review", "changes", NUMBER="7", BRANCH="claude/issue-42")
    comment = next(c for c in calls if c[:2] == ["pr", "comment"])
    assert _body(comment).startswith("<!-- agent-review -->")
    assert BIG.rstrip() in _body(comment)


def test_an_arbiter_ruling_over_128_kib_is_commented(tmp_path: Path) -> None:
    calls = _big_run(tmp_path, "arbitrate", "merge", NUMBER="7", BRANCH="claude/issue-42")
    comment = next(c for c in calls if c[:2] == ["pr", "comment"])
    assert _body(comment).startswith("<!-- agent-arbiter -->")
    assert BIG.rstrip() in _body(comment)


def test_a_verify_report_over_128_kib_is_commented(tmp_path: Path) -> None:
    calls = _big_run(tmp_path, "verify", "pass", NUMBER="42")
    comment = next(c for c in calls if c[:2] == ["issue", "comment"])
    assert BIG.rstrip() in _body(comment)


def test_no_gh_call_takes_a_body_on_its_command_line() -> None:
    # Every body goes through gh_body, so none can hit the 128 KiB cap on one argument.
    text = SCRIPT.read_text()
    assert not re.findall(r"--body[ =]", text)


# A mktemp that hands out /dev/full for a body file: the write fails with "No space left on
# device", as on a full disk. FAKE_MKTEMP=fail makes the body file's mktemp fail instead,
# as in a directory it can't write to. A directory (-d) still comes from the real mktemp.
FAKE_MKTEMP = r"""#!/usr/bin/env bash
if [ "$1" = -p ]; then
  [ "$FAKE_MKTEMP" = fail ] && { echo "mktemp: Permission denied" >&2; exit 1; }
  echo /dev/full; exit 0
fi
exec REAL_MKTEMP "$@"
"""


def _with_fake_mktemp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, how: str
) -> tuple[subprocess.CompletedProcess[str], list[list[str]]]:
    # _run puts its own bin first on PATH, so the fake goes in a directory after it.
    fake = tmp_path / "fake"
    fake.mkdir(parents=True)
    real = shutil.which("mktemp")
    assert real
    (fake / "mktemp").write_text(FAKE_MKTEMP.replace("REAL_MKTEMP", real))
    (fake / "mktemp").chmod(0o755)
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    monkeypatch.setenv("PATH", f"{fake}:{os.environ['PATH']}")
    verdict = json.dumps({"status": "pass", "summary": "All criteria hold."})
    return _run(run_dir, MODE="verify", NUMBER="42", RESULT=verdict, FAKE_MKTEMP=how)


@pytest.mark.parametrize("how", ["full", "fail"])
def test_a_body_that_cant_be_written_stops_the_script_before_gh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    # A truncated body must never be posted. A failed write (a full disk) or a body file
    # that can't be made (an unwritable directory) ends the script before gh is called.
    result, calls = _with_fake_mktemp(tmp_path, monkeypatch, how)
    assert result.returncode != 0
    assert not any("--body-file" in c for c in calls), calls
    assert "couldn't write a body" in result.stderr, result.stderr


def test_triage_leaves_no_temp_file_behind(tmp_path: Path) -> None:
    tmp = tmp_path / "tmp"
    tmp.mkdir()
    result_file = tmp_path / "result.json"
    triage = [_triage(1, "dropped"), _triage(2, "later")]
    result_file.write_text(json.dumps({"status": "done", "summary": "s", "triage": triage}))
    result, _ = _run(
        tmp_path,
        MODE="triage",
        NUMBER="88",
        BRANCH="staging",
        RESULT_FILE=str(result_file),
        TRIAGE_ITEMS="1 2",
        FAKE_BODY_FILE=_tracker_file(tmp_path),
        TMPDIR=str(tmp),
    )
    assert result.returncode == 0, result.stderr
    assert not list(tmp.iterdir())
