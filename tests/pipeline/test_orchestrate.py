"""orchestrate.sh, one dry-run pass against a fake GitHub.

The fake gh answers reads from a JSON state file and applies --jq with the real jq, as gh
does. hold.py and pipeline_bug.py are stubbed: they have tests of their own. In a dry run
every write goes through act, which logs it as "orchestrator: → gh ...", so the tests
assert on those lines.
"""

import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

SCRIPTS = Path(__file__).resolve().parents[2] / "pipeline" / "scripts"

FAKE_GH = r"""#!/usr/bin/env python3
import json, os, re, subprocess, sys

args = sys.argv[1:]
with open(os.environ["FAKE_LOG"], "a") as f:
    f.write(" ".join(args) + "\n")
with open(os.environ["FAKE_STATE"]) as f:
    state = json.load(f)

VALUED = {"-R", "--label", "--state", "--json", "--jq", "--limit", "--workflow", "--commit",
          "--branch", "--status", "--head", "--milestone", "-H", "--search", "--job"}
pos, opts = [], {}
i = 0
while i < len(args):
    a = args[i]
    if a in VALUED:
        opts.setdefault(a, []).append(args[i + 1])
        i += 2
    elif a.startswith("-"):
        i += 1
    else:
        pos.append(a)
        i += 1

def one(name, default=None):
    return opts.get(name, [default])[0]

def names(item):
    return {lb["name"] for lb in item.get("labels", [])}

def matches(item, open_word):
    want = one("--state", "open")
    st = item.get("state", "OPEN")
    if want != "all" and st != {"open": "OPEN", "closed": "CLOSED", "merged": "MERGED"}[want]:
        return False
    if not set(opts.get("--label", [])) <= names(item):
        return False
    ms = one("--milestone")
    if ms is not None and (item.get("milestone") or {}).get("title") != ms:
        return False
    head = one("--head")
    return head is None or item.get("headRefName") == head

def find(kind, n):
    pool = state["prs"] if kind == "pr" else state["issues"] + state["prs"]
    for it in pool:
        if str(it["number"]) == n:
            return it
    sys.exit(f"fake gh: no {kind} #{n}")

verb = " ".join(pos[:2])
if verb == "run list":
    data = state.get("runs", {}).get(one("--workflow"), [])
elif verb == "run view" and one("--job") is not None:
    sys.stdout.write(state.get("job_logs", {}).get(one("--job"), ""))
    sys.exit(0)
elif verb == "run view":
    data = {"jobs": state.get("run_jobs", {}).get(pos[2], [])}
elif verb == "issue list":
    data = [it for it in state["issues"] if matches(it, "OPEN")]
elif verb == "pr list":
    data = [it for it in state["prs"] if matches(it, "OPEN")]
elif verb in ("issue view", "pr view"):
    data = find(pos[0], pos[2])
elif pos[0] == "api":
    path = pos[1]
    if m := re.fullmatch(r"repos/[^/]+/[^/]+/issues/(\d+)/comments", path):
        data = [{"body": b} for b in state.get("comments", {}).get(m.group(1), [])]
    elif re.fullmatch(r"repos/[^/]+/[^/]+/issues/\d+/timeline", path):
        data = []
    elif re.match(r"repos/[^/]+/[^/]+/milestones", path):
        data = state.get("milestones", [])
    elif m := re.fullmatch(r"repos/[^/]+/[^/]+/commits/(\w+)/statuses", path):
        data = state.get("statuses", {}).get(m.group(1), [])
    else:
        sys.exit(f"fake gh: unexpected api call {path}")
else:
    sys.exit(f"fake gh: unexpected call {' '.join(args)}")

jq = one("--jq")
if jq is None:
    print(json.dumps(data))
else:
    out = subprocess.run(["jq", "-r", jq], input=json.dumps(data), text=True,
                         capture_output=True, check=True)
    sys.stdout.write(out.stdout)
"""

FAKE_PIPELINE_BUG = """import os, shutil, sys
if "--open-steps" in sys.argv:
    sys.stdout.write(os.environ.get("FAKE_OPEN_STEPS", ""))
    sys.exit(int(os.environ.get("FAKE_OPEN_STEPS_RC", "0")))
if os.environ.get("FAKE_BUG_LOGS"):
    shutil.copy(sys.argv[sys.argv.index("--log-file") + 1], os.environ["FAKE_BUG_LOGS"])
print("0")
"""

FAKE_HOLD = """import os
if os.environ.get("FAKE_HOLDING"):
    with open(os.environ["HOLD_ACTIVE_FILE"], "w") as f:
        f.write(os.environ["FAKE_HOLDING"])
"""


def _labels(*names: str) -> list[dict[str, str]]:
    return [{"name": n} for n in names]


def _issue(n: int, *labels: str, state: str = "OPEN", title: str = "") -> dict[str, Any]:
    return {
        "number": n,
        "state": state,
        "labels": _labels(*labels),
        "body": "",
        "title": title or f"Issue {n}",
        "milestone": {"title": "M1 Basics"},
    }


def _pr(n: int, issue: int, *labels: str, state: str = "OPEN") -> dict[str, Any]:
    return {
        "number": n,
        "state": state,
        "labels": _labels(*labels),
        "headRefName": f"claude/issue-{issue}",
        "headRefOid": f"sha{n}",
        "mergeable": "MERGEABLE",
        "title": f"PR {n}",
        "body": "",
    }


def _state(
    issues: list[dict[str, Any]],
    prs: list[dict[str, Any]] | None = None,
    comments: dict[str, list[str]] | None = None,
) -> dict[str, Any]:
    deployed = {"status": "completed", "conclusion": "success", "headSha": "s", "databaseId": 1}
    return {
        "issues": issues,
        "prs": prs or [],
        "comments": comments or {},
        "runs": {"agent.yml": [], "deploy-staging.yml": [deployed], "ci.yml": []},
        "milestones": [],
    }


def _run(
    tmp_path: Path, state: dict[str, Any], **env: str
) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    scripts = tmp_path / "scripts"
    scripts.mkdir(parents=True)
    shutil.copy(SCRIPTS / "orchestrate.sh", scripts / "orchestrate.sh")
    (scripts / "pipeline_bug.py").write_text(FAKE_PIPELINE_BUG)
    (scripts / "hold.py").write_text(FAKE_HOLD)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "gh").write_text(FAKE_GH)
    (bin_dir / "gh").chmod(0o755)
    (tmp_path / "state.json").write_text(json.dumps(state))
    log = tmp_path / "calls.log"
    log.touch()
    result = subprocess.run(
        ["bash", str(scripts / "orchestrate.sh")],
        capture_output=True,
        text=True,
        timeout=60,
        env={
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "GITHUB_REPOSITORY": "o/r",
            "DRY_RUN": "true",
            "FAKE_LOG": str(log),
            "FAKE_STATE": str(tmp_path / "state.json"),
            **env,
        },
    )
    return result, log.read_text().splitlines()


def _acts(result: subprocess.CompletedProcess[str]) -> list[str]:
    return [ln.removeprefix("orchestrator: → ") for ln in result.stdout.splitlines() if "→ " in ln]


def _builds(result: subprocess.CompletedProcess[str]) -> list[str]:
    return [a for a in _acts(result) if a.startswith("gh workflow run agent.yml")]


def test_nothing_to_do(tmp_path: Path) -> None:
    result, _ = _run(tmp_path, _state([]))
    assert result.returncode == 0, result.stderr
    assert "nothing to do" in result.stdout
    assert _acts(result) == []


# --- release_blocked -------------------------------------------------------------------


def _blocked(bug_labels: tuple[str, ...], bug_state: str = "OPEN") -> dict[str, Any]:
    return _state(
        [
            _issue(10, "blocked-by-pipeline", "try-2"),
            _issue(77, "pipeline", "bug", *bug_labels, state=bug_state),
        ],
        comments={"10": ["Waiting on pipeline bug #77."]},
    )


RELEASE = "gh issue edit 10 -R o/r --remove-label blocked-by-pipeline --remove-label try-2"


def test_release_when_the_bug_closed(tmp_path: Path) -> None:
    result, _ = _run(tmp_path, _blocked((), bug_state="CLOSED"))
    assert result.returncode == 0, result.stderr
    assert RELEASE in _acts(result)


def test_release_when_the_bugs_fix_is_being_verified(tmp_path: Path) -> None:
    # The bug can only be verified by its step running again, so the work behind it goes.
    result, _ = _run(tmp_path, _blocked(("verifying",)))
    assert result.returncode == 0, result.stderr
    assert RELEASE in _acts(result)


def test_no_release_while_the_bug_is_unfixed(tmp_path: Path) -> None:
    result, _ = _run(tmp_path, _blocked(("ready",)))
    assert result.returncode == 0, result.stderr
    assert RELEASE not in _acts(result)


# --- step 7 order ----------------------------------------------------------------------


def _ready(*extra: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        _issue(1, "ready", "kind:chunk"),
        _issue(2, "ready", "bug"),
        _issue(4, "ready", "priority", "eddie"),
        _issue(5, "ready", "eddie"),
        _issue(3, "ready", "pipeline", "bug"),
        *extra,
    ]


def _built(result: subprocess.CompletedProcess[str]) -> str:
    builds = _builds(result)
    assert len(builds) == 1, result.stdout
    return builds[0].rsplit("number=", 1)[1]


def test_pipeline_bug_goes_first_after_a_deploy_fix(tmp_path: Path) -> None:
    result, _ = _run(tmp_path / "a", _state(_ready()))
    assert result.returncode == 0, result.stderr
    assert _built(result) == "3"

    result, _ = _run(tmp_path / "b", _state(_ready(_issue(6, "ready", "bug", "deploy-failure"))))
    assert result.returncode == 0, result.stderr
    assert _built(result) == "6"


def test_pipeline_bug_starts_while_the_lane_is_parked(tmp_path: Path) -> None:
    parked = [_pr(20, 1, "agent-pr", "needs-human")]
    result, _ = _run(tmp_path / "a", _state(_ready(), prs=parked))
    assert result.returncode == 0, result.stderr
    assert _built(result) == "3"

    # Eddie's priority issue may start while parked too, so leave it out here.
    without = [i for i in _ready() if i["number"] not in (3, 4)]
    result, _ = _run(tmp_path / "b", _state(without, prs=parked))
    assert result.returncode == 0, result.stderr
    assert _builds(result) == []


# --- Eddie's reply on a human task ---------------------------------------------------------

HUMAN_RUN = "gh workflow run agent.yml -R o/r --ref staging -f mode=human -f number=8"
CLEAR_REPLY = "gh issue edit 8 -R o/r --remove-label human-reply"


def _reply(*extra: dict[str, Any]) -> list[dict[str, Any]]:
    return [_issue(8, "human-task", "needs-human", "human-reply"), *extra]


def test_human_reply_is_read(tmp_path: Path) -> None:
    result, _ = _run(tmp_path, _state(_reply()))
    assert result.returncode == 0, result.stderr
    acts = _acts(result)
    assert CLEAR_REPLY in acts
    assert HUMAN_RUN in acts
    assert acts.index(CLEAR_REPLY) < acts.index(HUMAN_RUN)


def test_human_task_without_a_reply_is_left_alone(tmp_path: Path) -> None:
    result, _ = _run(tmp_path, _state([_issue(8, "human-task", "needs-human")]))
    assert result.returncode == 0, result.stderr
    assert _acts(result) == []


def test_parked_deploy_fix_does_not_block_a_human_reply(tmp_path: Path) -> None:
    parked = _issue(6, "ready", "bug", "deploy-failure", "needs-human")
    result, _ = _run(tmp_path, _state(_reply(parked)))
    assert result.returncode == 0, result.stderr
    assert HUMAN_RUN in _acts(result)


def test_ready_deploy_fix_goes_before_a_human_reply(tmp_path: Path) -> None:
    result, _ = _run(tmp_path, _state(_reply(_issue(6, "ready", "bug", "deploy-failure"))))
    assert result.returncode == 0, result.stderr
    assert HUMAN_RUN not in _acts(result)
    assert _built(result) == "6"


def test_human_reply_is_read_during_a_priority_hold(tmp_path: Path) -> None:
    result, _ = _run(
        tmp_path, _state(_reply(_issue(4, "ready", "priority", "eddie"))), FAKE_HOLDING="4"
    )
    assert result.returncode == 0, result.stderr
    assert HUMAN_RUN in _acts(result)


# --- a fix Eddie merged by hand ------------------------------------------------------------


def test_hand_merged_fix_goes_to_verification(tmp_path: Path) -> None:
    # The broken orchestrator couldn't merge its own fix, so Eddie did. Without this the
    # bug would stay ready and be built again.
    merged = [_pr(9, 3, "agent-pr", state="MERGED")]
    result, _ = _run(tmp_path, _state([_issue(3, "ready", "pipeline", "bug")], prs=merged))
    assert result.returncode == 10, result.stderr
    acts = _acts(result)
    assert "gh issue edit 3 -R o/r --add-label verifying --remove-label ready" in acts
    assert any(a.startswith("gh issue comment 3") and "Merged in #9." in a for a in acts)
    assert _builds(result) == []


def test_issue_back_to_ready_after_its_merge_is_built(tmp_path: Path) -> None:
    # The merge step already moved it once and said so; a failed verification sent it back.
    merged = [_pr(9, 3, "agent-pr", state="MERGED")]
    said = {"3": ["Merged in #9. It will be verified on staging after the deploy."]}
    state = _state([_issue(3, "ready", "pipeline", "bug")], prs=merged, comments=said)
    result, _ = _run(tmp_path, state)
    assert result.returncode == 0, result.stderr
    assert _built(result) == "3"


# --- the bug filer itself is broken ----------------------------------------------------------


def test_unreadable_open_steps_runs_every_side_step(tmp_path: Path) -> None:
    result, _ = _run(tmp_path, _state([]), FAKE_OPEN_STEPS_RC="1")
    assert result.returncode == 0, result.stderr
    assert "couldn't read the open pipeline bugs" in result.stdout
    assert "nothing to do" in result.stdout


# --- an agent run that keeps ending without a result -----------------------------------------


def test_capped_run_tails_each_failed_job(tmp_path: Path) -> None:
    # publish's long Report log used to bury the work job's error, because the last 50
    # lines of the whole run were all publish.
    state = _state([_issue(1, "ready", "kind:chunk", "attempt-1", "attempt-2", "attempt-3")])
    run = {
        "databaseId": 500,
        "displayTitle": "Agent build #1",
        "url": "https://x/runs/500",
        "status": "completed",
        "event": "workflow_dispatch",
    }
    state["runs"]["agent.yml"] = [run]
    state["run_jobs"] = {
        "500": [
            # A job that hits its timeout-minutes ends as cancelled.
            {"databaseId": 51, "name": "work", "conclusion": "cancelled"},
            {"databaseId": 52, "name": "publish", "conclusion": "failure"},
            {"databaseId": 53, "name": "brief", "conclusion": "success"},
        ]
    }
    state["job_logs"] = {
        "51": "work: uv sync failed\n",
        "52": "".join(f"publish report line {i}\n" for i in range(200)),
        "53": "brief should not be read\n",
    }
    logs = tmp_path / "bug-logs.txt"
    result, _ = _run(tmp_path, state, FAKE_BUG_LOGS=str(logs))
    assert result.returncode == 10, result.stderr
    text = logs.read_text()
    assert "work: uv sync failed" in text
    assert "=== https://x/runs/500, job work" in text
    assert "=== https://x/runs/500, job publish" in text
    assert "publish report line 199" in text
    assert "publish report line 149" not in text  # each job is capped on its own
    assert "brief should not be read" not in text
