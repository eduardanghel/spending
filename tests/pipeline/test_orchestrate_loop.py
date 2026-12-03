"""orchestrate-loop.sh: when the reconciler itself is broken, the loop still starts the fix.

The loop runs with a fake orchestrate.sh that always fails, a fake pipeline_bug.py that
files bug #77, and a fake gh that logs what it's asked and answers from env vars.
FAKE_CI_PENDING=N makes CI on the fix PR unfinished for the first N looks. FAKE_RC makes
every pass exit with that code instead, and FAKE_RCS="a b ..." makes pass N exit with the
Nth (the last repeats). FAKE_FRESH is what the first pass writes as its fresh wait.
"""

import importlib.util
import os
import re
import shutil
import subprocess
from pathlib import Path
from types import ModuleType

import pytest

SCRIPTS = Path(__file__).resolve().parents[2] / "pipeline" / "scripts"
BUG = "77"
SHA = "abc123"

# A body must come as --body-file, never inline. It's logged as the text it holds, since
# the file is gone by the time a test looks.
FAKE_GH = r"""#!/usr/bin/env bash
logged=() prev=""
for a in "$@"; do
  [ "$a" != --body ] || { echo "fake gh: inline --body in $*" >&2; exit 3; }
  if [ "$prev" = --body-file ]; then logged+=("$(cat "$a")"); else logged+=("$a"); fi
  prev=$a
done
echo "${logged[*]}" >> "$FAKE_LOG"
case "$*" in
  "workflow run"*|"label create"*) ;;
  *"run list"*agent.yml*"Agent build #"*) echo "${FAKE_BUILDS:-0}" ;;
  *"run list"*agent.yml*"Agent review #"*) echo "${FAKE_REVIEWS:-0}" ;;
  *"run list"*agent.yml*"Agent fix #"*) echo "${FAKE_FIXES:-0}" ;;
  *"run list"*agent.yml*)
    [ -z "${FAKE_GH_FAILS:-}" ] || exit 1
    echo "${FAKE_IN_FLIGHT:-0}" ;;
  *"run list"*ci.yml*)
    looks=$(( $(cat "$FAKE_LOG.ci" 2>/dev/null || echo 0) + 1 )); echo "$looks" > "$FAKE_LOG.ci"
    if [ "$looks" -gt "${FAKE_CI_PENDING:-0}" ]; then echo "${FAKE_CI:-}"; fi ;;
  "pr list"*) echo "${FAKE_PR:-}" ;;
  "issue list"*) echo "${FAKE_FALLBACK_OPEN:-}" ;;
  "issue create"*)
    [ -z "${FAKE_CREATE_FAILS:-}" ] || exit 1
    prev=""
    for a in "$@"; do [ "$prev" != --body-file ] || cat "$a" > "$FAKE_LOG.body"; prev=$a; done
    echo "https://github.com/o/r/issues/78" ;;
  "api"*) echo "${FAKE_REVIEW:-}" ;;
  "pr view"*"still failing"*) echo "${FAKE_SAID_CAP:-0}" ;;
  "pr view"*"review runs"*) echo "${FAKE_SAID_REVIEWS:-0}" ;;
  "pr view"*"self-fix-handover"*) echo "${FAKE_HANDOVERS:-0}" ;;
  "pr view"*) echo "${FAKE_COMMENTS:-0}" ;;
  "issue view"*"CI hasn't started"*) echo "${FAKE_SAID_STUCK:-0}" ;;
  "issue view"*) echo "${FAKE_SAID_BUILDS:-0}" ;;
  "pr comment"*|"issue comment"*) ;;
  *) echo "unexpected gh call: $*" >&2; exit 2 ;;
esac
"""

# Like the real one: no shebang and not executable, so the loop must run it with python3.
FAKE_BUG = f"""import sys
with open(__import__("os").environ["FAKE_LOG"], "a") as f:
    f.write("pipeline_bug " + " ".join(sys.argv[1:]) + "\\n")
print(__import__("os").environ.get("FAKE_BUG_OUT", "{BUG}"))
sys.exit(int(__import__("os").environ.get("FAKE_BUG_RC", "0")))
"""

FAKE_ORCHESTRATE = """#!/usr/bin/env bash
if [ -n "${FAKE_RC:-}${FAKE_RCS:-}" ]; then
  echo "pass" >> "$FAKE_LOG"
  passes=$(grep -c '^pass$' "$FAKE_LOG")
  if [ "$passes" = 1 ] && [ -n "${FAKE_FRESH:-}" ]; then echo "$FAKE_FRESH" > "$FRESH_WAIT_FILE"; fi
  if [ -n "${FAKE_RCS:-}" ]; then
    read -ra rcs <<<"$FAKE_RCS"; i=$((passes - 1))
    [ "$i" -lt "${#rcs[@]}" ] || i=$((${#rcs[@]} - 1))
    exit "${rcs[$i]}"
  fi
  exit "$FAKE_RC"
fi
if [ -n "${FAKE_LONG:-}" ]; then
  for i in $(seq 200); do printf '%s %0900d\\n' "$i" 0; done
fi
echo "orchestrate: boom on purpose" >&2
exit 1
"""


def _run(tmp_path: Path, **env: str) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    scripts = tmp_path / "scripts"
    scripts.mkdir(parents=True)
    for name in ("orchestrate-loop.sh", "gh_body.sh"):
        shutil.copy(SCRIPTS / name, scripts / name)
    (scripts / "orchestrate.sh").write_text(FAKE_ORCHESTRATE)
    (scripts / "orchestrate.sh").chmod(0o755)
    (scripts / "pipeline_bug.py").write_text(FAKE_BUG)
    (scripts / "pipeline_bug.py").chmod(0o644)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(parents=True)
    (bin_dir / "gh").write_text(FAKE_GH)
    (bin_dir / "gh").chmod(0o755)
    log = tmp_path / "calls.log"
    log.touch()
    result = subprocess.run(
        ["bash", str(scripts / "orchestrate-loop.sh")],
        capture_output=True,
        text=True,
        timeout=60,
        env={
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "GITHUB_REPOSITORY": "o/r",
            "GITHUB_SERVER_URL": "https://github.com",
            "GITHUB_RUN_ID": "1",
            "ERROR_SECONDS": "0",
            "POLL_SECONDS": "0",
            "FAKE_LOG": str(log),
            **env,
        },
    )
    return result, log.read_text().splitlines()


def _dispatches(calls: list[str]) -> list[str]:
    return [c for c in calls if c.startswith("workflow run agent.yml")]


def test_three_failures_file_a_bug_and_dispatch_build(tmp_path: Path) -> None:
    result, calls = _run(tmp_path)
    assert result.returncode == 0, result.stderr
    bug_calls = [c for c in calls if c.startswith("pipeline_bug")]
    assert len(bug_calls) == 1
    assert "--step orchestrate" in bug_calls[0]
    dispatches = _dispatches(calls)
    assert len(dispatches) == 1
    assert "-f mode=build" in dispatches[0]
    assert f"-f number={BUG}" in dispatches[0]


def test_open_fix_pr_gets_a_review_dispatch(tmp_path: Path) -> None:
    result, calls = _run(tmp_path, FAKE_PR=f"5 {SHA}", FAKE_CI="success", FAKE_REVIEW="")
    assert result.returncode == 0, result.stderr
    dispatches = _dispatches(calls)
    assert len(dispatches) == 1
    assert "-f mode=review" in dispatches[0]
    assert "-f number=5" in dispatches[0]
    assert not any(c.startswith("pr comment") for c in calls)


def _comments(calls: list[str]) -> list[str]:
    return [c for c in calls if c.startswith(("pr comment", "issue comment"))]


def test_failed_review_dispatches_fix(tmp_path: Path) -> None:
    result, calls = _run(tmp_path, FAKE_PR=f"5 {SHA}", FAKE_CI="success", FAKE_REVIEW="failure")
    assert result.returncode == 0, result.stderr
    dispatches = _dispatches(calls)
    assert len(dispatches) == 1
    assert "-f mode=fix" in dispatches[0]
    assert "-f number=5" in dispatches[0]


def test_failed_ci_dispatches_fix(tmp_path: Path) -> None:
    result, calls = _run(tmp_path, FAKE_PR=f"5 {SHA}", FAKE_CI="failure")
    assert result.returncode == 0, result.stderr
    assert "-f mode=fix" in _dispatches(calls)[0]


def test_fix_rounds_capped_asks_eddie_once(tmp_path: Path) -> None:
    env = {
        "FAKE_PR": f"5 {SHA}",
        "FAKE_CI": "success",
        "FAKE_REVIEW": "failure",
        "FAKE_FIXES": "3",
    }
    result, calls = _run(tmp_path, **env)
    assert result.returncode == 0, result.stderr
    assert _dispatches(calls) == []
    comments = _comments(calls)
    assert len(comments) == 1
    assert "still failing after 3 fix rounds" in comments[0]

    again, calls = _run(tmp_path / "second", **env, FAKE_SAID_CAP="1")
    assert again.returncode == 0, again.stderr
    assert _comments(calls) == []


def test_build_cap_asks_eddie_once(tmp_path: Path) -> None:
    result, calls = _run(tmp_path, FAKE_BUILDS="3")
    assert result.returncode == 0, result.stderr
    assert _dispatches(calls) == []
    comments = _comments(calls)
    assert len(comments) == 1
    assert comments[0].startswith(f"issue comment {BUG}")
    assert "couldn't produce a fix in 3 tries" in comments[0]

    again, calls = _run(tmp_path / "second", FAKE_BUILDS="3", FAKE_SAID_BUILDS="1")
    assert again.returncode == 0
    assert _comments(calls) == []


def test_in_flight_run_dispatches_nothing(tmp_path: Path) -> None:
    for name, env in [("busy", {"FAKE_IN_FLIGHT": "1"}), ("unknown", {"FAKE_GH_FAILS": "1"})]:
        result, calls = _run(tmp_path / name, **env)
        assert result.returncode == 0, result.stderr
        assert _dispatches(calls) == []
        assert _comments(calls) == []


def test_review_runs_capped_asks_eddie_once(tmp_path: Path) -> None:
    env = {"FAKE_PR": f"5 {SHA}", "FAKE_CI": "success", "FAKE_REVIEW": "", "FAKE_REVIEWS": "3"}
    result, calls = _run(tmp_path, **env)
    assert result.returncode == 0, result.stderr
    assert _dispatches(calls) == []
    comments = _comments(calls)
    assert len(comments) == 1
    assert "3 review runs" in comments[0]

    again, calls = _run(tmp_path / "second", **env, FAKE_SAID_REVIEWS="1")
    assert again.returncode == 0, again.stderr
    assert _comments(calls) == []


def test_pending_review_is_reviewed_again(tmp_path: Path) -> None:
    # A fix run that disputes findings leaves the review pending: it needs another review.
    result, calls = _run(tmp_path, FAKE_PR=f"5 {SHA}", FAKE_CI="success", FAKE_REVIEW="pending")
    assert result.returncode == 0, result.stderr
    dispatches = _dispatches(calls)
    assert len(dispatches) == 1
    assert "-f mode=review" in dispatches[0]


def test_waits_for_the_fix_prs_ci(tmp_path: Path) -> None:
    # CI on a branch doesn't wake the orchestrator, so the loop polls it.
    env = {"FAKE_PR": f"5 {SHA}", "FAKE_CI": "success", "FAKE_CI_PENDING": "2"}
    result, calls = _run(tmp_path, **env)
    assert result.returncode == 0, result.stderr
    assert len([c for c in calls if "ci.yml" in c]) == 3
    assert "-f mode=review" in _dispatches(calls)[0]


HANDOVER = {"FAKE_PR": f"5 {SHA}", "LOOP_BUDGET": "3", "POLL_SECONDS": "1"}
STUCK = "fix PR's CI hasn't started"


def test_hands_over_when_ci_outlasts_the_budget(tmp_path: Path) -> None:
    result, calls = _run(tmp_path, **HANDOVER)
    assert result.returncode == 0, result.stderr
    assert _dispatches(calls) == []
    assert any(c.startswith("workflow run orchestrator.yml") for c in calls)
    # The handover is counted with a marker for this head on the PR.
    assert any(c.startswith("pr comment 5") for c in calls)
    assert f"<!-- self-fix-handover: {SHA} -->" in "\n".join(calls)


def test_third_handover_for_the_same_head_asks_eddie_once(tmp_path: Path) -> None:
    result, calls = _run(tmp_path, **HANDOVER, FAKE_HANDOVERS="2")
    assert result.returncode == 0, result.stderr
    assert not any(c.startswith("workflow run") for c in calls)
    asks = [c for c in calls if c.startswith(f"issue comment {BUG}")]
    assert len(asks) == 1
    assert STUCK in asks[0]

    again, calls = _run(tmp_path / "second", **HANDOVER, FAKE_HANDOVERS="2", FAKE_SAID_STUCK="1")
    assert again.returncode == 0, again.stderr
    assert _comments(calls) == []
    assert not any(c.startswith("workflow run") for c in calls)


FALLBACK = "Pipeline: orchestrate failed (bug filer also failed)"


def test_broken_bug_filer_files_a_plain_issue(tmp_path: Path) -> None:
    result, calls = _run(tmp_path, FAKE_BUG_RC="1")
    assert result.returncode == 0, result.stderr
    created = [c for c in calls if c.startswith("issue create")]
    assert len(created) == 1
    assert FALLBACK in created[0]
    for label in ("pipeline", "bug", "ready"):
        assert f"--label {label}" in created[0]
    # The body spans several log lines. Only the issue body carries the pass's log text.
    assert "orchestrate: boom on purpose" in "\n".join(calls)
    dispatches = _dispatches(calls)
    assert len(dispatches) == 1
    assert "-f number=78" in dispatches[0]


def _pipeline_bug() -> ModuleType:
    spec = importlib.util.spec_from_file_location("pipeline_bug", SCRIPTS / "pipeline_bug.py")
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_plain_issue_carries_the_bug_filers_marker(tmp_path: Path) -> None:
    # When the outage is over, pipeline_bug.py must find this bug for the same failure
    # and not file a second one: the marker is how it recognises its own bugs.
    result, _ = _run(tmp_path, FAKE_BUG_RC="1")
    assert result.returncode == 0, result.stderr
    body = (tmp_path / "calls.log.body").read_text()
    pb = _pipeline_bug()
    error = "orchestrate: pass exited 1 three times in a row"
    assert pb.parse_signature(body) == pb.signature("orchestrate", error)


def test_marker_matches_the_filers_for_awkward_errors(tmp_path: Path) -> None:
    # The shell and Python must agree on every first line, or the filers miss each other.
    pb = _pipeline_bug()
    awkward = ["  a > b && c --> d  ", "é" * 130, '"quoted" \\ back']
    for first in awkward:
        err = tmp_path / "err.txt"
        err.write_text(f"\n  \n{first}\nsecond line\n")
        script = f'source <(sed -n "/^failure_marker()/,/^}}/p" {SCRIPTS / "orchestrate-loop.sh"})'
        out = subprocess.run(
            ["bash", "-c", f'{script}; failure_marker "$1"', "_", str(err)],
            capture_output=True,
            text=True,
            check=True,
            env={**os.environ, "LC_ALL": "C.UTF-8"},
        ).stdout.strip()
        assert out == f"<!-- pipeline-failure: {pb._escape(pb.signature('orchestrate', first))} -->"
        assert pb.parse_signature(out) == pb.signature("orchestrate", first)


def test_plain_issue_reuses_a_bug_the_filer_made(tmp_path: Path) -> None:
    # The reverse: a bug pipeline_bug.py filed for this failure counts, whatever its title.
    result, calls = _run(tmp_path, FAKE_BUG_RC="1", FAKE_FALLBACK_OPEN="80")
    assert result.returncode == 0, result.stderr
    listing = next(c for c in calls if c.startswith("issue list"))
    assert "<!-- pipeline-failure: orchestrate:orchestrate: pass exited 1" in listing


def test_fallback_body_is_capped(tmp_path: Path) -> None:
    result, _ = _run(tmp_path, FAKE_BUG_RC="1", FAKE_LONG="1")
    assert result.returncode == 0, result.stderr
    body = (tmp_path / "calls.log.body").read_text()
    assert len(body) < 60000
    assert max(len(line) for line in body.splitlines()) <= 500
    assert "\n200 000" in body  # the newest lines are kept
    assert "\n60 000" not in body  # the oldest go first


def test_broken_bug_filer_reuses_the_open_plain_issue(tmp_path: Path) -> None:
    result, calls = _run(tmp_path, FAKE_BUG_RC="1", FAKE_FALLBACK_OPEN="80")
    assert result.returncode == 0, result.stderr
    assert not any(c.startswith("issue create") for c in calls)
    assert "-f number=80" in _dispatches(calls)[0]


def test_no_bug_at_all_exits_with_pass_code(tmp_path: Path) -> None:
    result, calls = _run(tmp_path, FAKE_BUG_RC="1", FAKE_CREATE_FAILS="1")
    assert result.returncode == 1
    assert _dispatches(calls) == []


def test_reviewed_fix_pr_asks_eddie_to_merge_once(tmp_path: Path) -> None:
    env = {"FAKE_PR": f"5 {SHA}", "FAKE_CI": "success", "FAKE_REVIEW": "success"}
    result, calls = _run(tmp_path, **env)
    assert result.returncode == 0, result.stderr
    assert _dispatches(calls) == []
    comments = [c for c in calls if c.startswith("pr comment")]
    assert len(comments) == 1
    assert "@eduardanghel The orchestrator is broken" in comments[0]
    assert "merge commit" in comments[0]

    again, calls = _run(tmp_path / "second", **env, FAKE_COMMENTS="1")
    assert again.returncode == 0, again.stderr
    assert not any(c.startswith("pr comment") for c in calls)


def test_mergeability_poll_capped_at_three(tmp_path: Path) -> None:
    # Each poll is a whole pass against the shared API budget. GitHub computes mergeability
    # in seconds, so three looks are plenty; after that the next wake-up or the cron looks.
    result, calls = _run(tmp_path, FAKE_RC="11")
    assert result.returncode == 0, result.stderr
    assert calls.count("pass") == 4  # the first pass, then three polls
    assert "polled 3 times" in result.stdout
    # No handover to a fresh run, which would only poll again.
    assert not any(c.startswith("workflow run orchestrator.yml") for c in calls), calls


def test_fresh_item_waits_out_its_window(tmp_path: Path) -> None:
    # A fresh item stays fresh for up to 2 minutes, longer than three quick polls. The loop
    # sleeps until it expires, once, and then runs a final pass, instead of giving up early.
    import time

    start = time.monotonic()
    result, calls = _run(tmp_path, FAKE_RCS="11 0", FAKE_FRESH="2", FRESH_MARGIN_SECONDS="0")
    assert result.returncode == 0, result.stderr
    assert calls.count("pass") == 2
    assert "looking again in 2s" in result.stdout
    assert time.monotonic() - start >= 2

    # Still waiting after that, on mergeability: it falls back to the capped polls.
    result, calls = _run(tmp_path / "b", FAKE_RC="11", FAKE_FRESH="1", FRESH_MARGIN_SECONDS="0")
    assert result.returncode == 0, result.stderr
    assert calls.count("pass") == 5  # the first, the fresh wait's, then three polls


def test_no_gh_call_takes_a_body_on_its_command_line() -> None:
    # Every body goes through gh_body, so none can hit the 128 KiB cap on one argument.
    text = (SCRIPTS / "orchestrate-loop.sh").read_text()
    assert not re.findall(r"--body[ =]", text)


def test_comments_and_bugs_get_their_bodies_as_files(tmp_path: Path) -> None:
    # The fake gh fails on an inline --body, so each of these would fail without a file.
    result, calls = _run(tmp_path / "ask", FAKE_BUILDS="3")
    assert result.returncode == 0, result.stderr
    assert any(c.startswith(f"issue comment {BUG} -R o/r --body-file @eduardanghel") for c in calls)

    result, calls = _run(tmp_path / "handover", **HANDOVER)
    assert result.returncode == 0, result.stderr
    assert any(c.startswith("pr comment 5 -R o/r --body-file CI on abc123") for c in calls)

    result, _ = _run(tmp_path / "bug", FAKE_BUG_RC="1")
    assert result.returncode == 0, result.stderr
    assert "orchestrate: boom on purpose" in (tmp_path / "bug" / "calls.log.body").read_text()


@pytest.mark.parametrize(
    "env", [{}, {"FAKE_BUG_RC": "1"}, {"FAKE_RCS": "11 0", "FAKE_FRESH": "0"}, HANDOVER]
)
def test_temp_files_go_when_the_loop_ends(tmp_path: Path, env: dict[str, str]) -> None:
    # The pass log, the fresh-wait file and the bug's files all live in $BODIES, which the
    # loop's one EXIT trap removes.
    tmpdir = tmp_path / "tmpdir"
    tmpdir.mkdir()
    result, _ = _run(tmp_path / "run", **env, TMPDIR=str(tmpdir), FRESH_MARGIN_SECONDS="0")
    assert result.returncode == 0, result.stderr
    assert list(tmpdir.iterdir()) == []
