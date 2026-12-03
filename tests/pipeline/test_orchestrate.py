"""orchestrate.sh, one dry-run pass against a fake GitHub.

The fake gh answers reads from a JSON state file and applies --jq with the real jq, as gh
does. A fake git answers the merge step's history reads from the same file. hold.py,
pipeline_bug.py, behind.sh and owner-feedback.sh are stubbed: they have tests of their own.
In a dry run every write goes through act, which logs it as "orchestrator: → gh ...", so
the tests assert on those lines.
"""

import json
import os
import re
import shutil
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

SCRIPTS = Path(__file__).resolve().parents[2] / "pipeline" / "scripts"

FAKE_GH = r"""#!/usr/bin/env python3
import json, os, re, subprocess, sys

args = sys.argv[1:]
# A --body-file is logged as the text it holds, as act logs it, since the file is gone by
# the time a test looks.
logged = list(args)
if "--body-file" in args:
    i = args.index("--body-file") + 1
    with open(args[i]) as f:
        logged[i] = "<<< " + f.read()
with open(os.environ["FAKE_LOG"], "a") as f:
    f.write(" ".join(a.replace("\n", " ") for a in logged) + "\n")  # one line per call
with open(os.environ["FAKE_STATE"]) as f:
    state = json.load(f)

VALUED = {"-R", "--label", "--state", "--json", "--jq", "--limit", "--workflow", "--commit",
          "--branch", "--status", "--head", "--milestone", "-H", "--search", "--job",
          "--body-file", "--title"}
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
    if one("--status") is not None:  # gh takes a conclusion here too, such as success
        data = [r for r in data if one("--status") in (r.get("status"), r.get("conclusion"))]
    data = data[: int(one("--limit", "20"))]
elif verb == "run view" and "--log-failed" in args and one("--job") is None:
    sys.stdout.write(state.get("failed_log", ""))
    sys.exit(0)
elif verb == "issue create":  # a write, as below
    print("https://github.com/o/r/issues/99")
    sys.exit(0)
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
elif verb in ("issue comment", "issue edit", "pr comment", "pr edit"):
    # Writes, which only reach here when DRY_RUN is off. FAKE_GH_FAIL lists the verbs that
    # fail, as gh does on a 502.
    if verb in os.environ.get("FAKE_GH_FAIL", "").split(","):
        sys.exit(f"HTTP 502: Bad Gateway ({verb} {pos[2]})")
    sys.exit(0)
elif pos[:2] == ["api", "rate_limit"]:
    left = state.get("rate_remaining", 5000)
    data = {"resources": {b: {"remaining": left, "reset": 1800000000} for b in ("core", "graphql")}}
elif pos[:2] == ["api", "graphql"]:
    # snapshot.py's two queries, answered from the same state as the REST calls.
    fields = dict(args[i + 1].split("=", 1) for i, a in enumerate(args) if a in ("-f", "-F"))
    page = {"hasNextPage": False, "endCursor": None}

    def conn(items):
        return {"nodes": [{"name": lb["name"]} for lb in items]}

    def is_open(it):
        return it.get("state", "OPEN") == "OPEN"

    def pr_node(p):
        seen, contexts = set(), []
        for s in state.get("statuses", {}).get(p["headRefOid"], []):  # newest first
            if s["context"] not in seen:
                seen.add(s["context"])
                contexts.append({"context": s["context"], "state": s["state"].upper()})
        commit = {"oid": p["headRefOid"], "status": {"contexts": contexts} if contexts else None}
        if state.get("tip_mismatch"):  # the branch's tip is an older, approved commit
            approved = [{"context": "agent-review", "state": "SUCCESS"}]
            commit = {"oid": "older", "status": {"contexts": approved}}
        keys = ("number", "title", "body", "headRefName", "headRefOid", "mergeable", "updatedAt")
        comments = state.get("comments", {}).get(str(p["number"]), [])
        return {**{k: p.get(k) for k in keys}, "mergeStateStatus": "CLEAN",
                "labels": conn(p["labels"]), "comments": {"totalCount": len(comments)},
                "headRef": {"target": commit}}

    def issue_node(it):
        keys = ("number", "state", "title", "body", "milestone", "updatedAt")
        return {**{k: it.get(k) for k in keys}, "labels": conn(it["labels"])}

    prs = state["prs"]
    if "pullRequests" in fields["query"]:
        merged = [{"number": p["number"], "headRefName": p["headRefName"],
                   "mergeCommit": {"oid": p["mergeCommit"]} if p.get("mergeCommit") else None,
                   "labels": conn(p["labels"])}
                  for p in prs if p.get("state") == "MERGED"]
        merged = sorted(merged, key=lambda p: -p["number"])[:100]  # the newest 100, as GitHub
        repo = {"open": {"pageInfo": page, "nodes": [pr_node(p) for p in prs if is_open(p)]},
                "merged": {"nodes": merged}}
    else:
        nodes = [issue_node(it) for it in state["issues"] if is_open(it)]
        repo = {"issues": {"pageInfo": page, "nodes": nodes},
                "milestones": {"nodes": state.get("milestones", [])}}
    data = {"data": {"repository": repo}}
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

# collect-followups.py fails for the PRs in FAKE_COLLECT_FAIL, as the real one does when
# gh keeps failing, and otherwise does nothing.
FAKE_COLLECT = """import os, sys
if sys.argv[1] in os.environ.get("FAKE_COLLECT_FAIL", "").split():
    sys.exit(f"collect-followups: gh pr view failed: HTTP 502 for #{sys.argv[1]}")
"""

# The orchestrator's temp files go when the pass ends, so the error file is recorded as a
# copy that outlasts it.
FAKE_PIPELINE_BUG = """import json, os, shutil, sys
if os.environ.get("FAKE_BUG_ARGS"):
    args = sys.argv[1:]
    if "--error-file" in args:
        i = args.index("--error-file") + 1
        kept = f"{os.environ['FAKE_BUG_ARGS']}.{os.getpid()}.error"
        shutil.copy(args[i], kept)
        args[i] = kept
    with open(os.environ["FAKE_BUG_ARGS"], "a") as f:
        f.write(json.dumps(args) + "\\n")
if "--open-steps" in sys.argv:
    sys.stdout.write(os.environ.get("FAKE_OPEN_STEPS", ""))
    sys.exit(int(os.environ.get("FAKE_OPEN_STEPS_RC", "0")))
if os.environ.get("FAKE_BUG_LOGS"):
    shutil.copy(sys.argv[sys.argv.index("--log-file") + 1], os.environ["FAKE_BUG_LOGS"])
print("0")
"""

# The orchestrator's git reads, from the state's "git" key:
#   merges: "sha subject" lines on staging's first-parent history since the last deploy
#   merge_files: {merge sha: files it changed}; any other merge changed app code
#   pr_files: {PR head sha: files the PR changes}
#   missing: commits the checkout doesn't have
#   deployed: merge commits that are ancestors of the last successful deploy
FAKE_GIT = r"""#!/usr/bin/env python3
import json, os, sys

args = sys.argv[1:]
with open(os.environ["FAKE_LOG"], "a") as f:
    f.write("git " + " ".join(args) + "\n")
with open(os.environ["FAKE_STATE"]) as f:
    git = json.load(f).get("git", {})
config = []
while args and args[0] == "-c":
    config.append(args[1])
    args = args[2:]

def show(path):
    # As git prints a path: quoted, with octal escapes, unless core.quotePath=false or -z.
    if "-z" in args or "core.quotePath=false" in config:
        return path
    raw = path.encode()
    plain = [32 <= b < 127 and b not in b'"\\' for b in raw]
    if all(plain):
        return path
    return '"' + "".join(chr(b) if ok else f"\\{b:03o}" for b, ok in zip(raw, plain)) + '"'

if args[0] == "fetch":
    sys.exit(0)
if args[0] == "cat-file":
    sys.exit(1 if args[-1].removesuffix("^{commit}") in git.get("missing", []) else 0)
if args[:2] == ["merge-base", "--is-ancestor"]:
    if git.get("ancestry_error"):
        sys.stderr.write(f"fatal: Not a valid commit name {args[2]}\n")
        sys.exit(128)
    sys.exit(0 if args[2] in git.get("deployed", []) else 1)
if args[0] == "log":
    for line in git.get("merges", []):
        print(line)
    sys.exit(0)
if args[0] == "diff":
    revs = [a for a in args[1:] if not a.startswith("-")]
    if len(revs) == 1:  # base...head: what the PR changes
        files = git.get("pr_files", {}).get(revs[0].split("...")[1], ["ledger/rules.py"])
    else:  # a merge commit's first parent against it
        files = git.get("merge_files", {}).get(revs[1], ["ledger/views.py"])
    sep = "\0" if "-z" in args else "\n"
    sys.stdout.write("".join(show(f) + sep for f in files))
    sys.exit(0)
sys.exit(f"fake git: unexpected call {' '.join(args)}")
"""

# Heads listed in FAKE_BEHIND are behind staging.
FAKE_BEHIND_SH = """#!/usr/bin/env bash
case " ${FAKE_BEHIND:-} " in *" $1 "*) echo behind ;; *) echo current ;; esac
"""

# Eddie's feedback on the PR, as owner-feedback.sh prints it.
FAKE_OWNER_FEEDBACK = """#!/usr/bin/env bash
echo "${FAKE_FEEDBACK:-[]}"
"""

FAKE_HOLD = """import os
if os.environ.get("FAKE_HOLD_SEEN"):
    with open(os.environ["FAKE_HOLD_SEEN"], "w") as f:
        f.write(os.environ.get("HOLD_IN_FLIGHT", "unset"))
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
    for name in ("snapshot.py", "gh_retry.py", "gh_body.sh"):
        shutil.copy(SCRIPTS / name, scripts / name)
    (scripts / "pipeline_bug.py").write_text(FAKE_PIPELINE_BUG)
    (scripts / "hold.py").write_text(FAKE_HOLD)
    (scripts / "collect-followups.py").write_text(FAKE_COLLECT)
    for name, text in (("behind.sh", FAKE_BEHIND_SH), ("owner-feedback.sh", FAKE_OWNER_FEEDBACK)):
        (scripts / name).write_text(text)
        (scripts / name).chmod(0o755)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, text in (("gh", FAKE_GH), ("git", FAKE_GIT)):
        (bin_dir / name).write_text(text)
        (bin_dir / name).chmod(0o755)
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


def test_quiet_pass_reads_state_in_a_few_calls(tmp_path: Path) -> None:
    # The workflow token's budget is shared by every run, so a pass with nothing to do
    # reads the state in its batch calls and nothing else.
    result, calls = _run(tmp_path, _state([_issue(1, "kind:chunk")]))
    assert result.returncode == 0, result.stderr
    assert "nothing to do" in result.stdout
    # snapshot.py's thirteen: agent runs are listed once per status, so none is missed,
    # and once unfiltered, because the filtered listings can lag.
    assert len(calls) <= 13, calls


def test_pass_stops_when_rate_low(tmp_path: Path) -> None:
    state = _state(_ready())
    state["rate_remaining"] = 150
    result, calls = _run(tmp_path, state)
    assert result.returncode == 0, result.stderr
    assert "API budget low (150 left), resuming after" in result.stdout
    assert _acts(result) == []
    assert calls == ["api rate_limit"]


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


def test_closed_mode_bug_releases_every_item_it_blocked(tmp_path: Path) -> None:
    # One bug for a mode blocks every item that hit its cap: issues and PRs alike.
    state = _state(
        [
            _issue(10, "blocked-by-pipeline", "attempt-3"),
            _issue(11, "blocked-by-pipeline", "attempt-3"),
            _issue(77, "pipeline", "bug", state="CLOSED"),
        ],
        prs=[_pr(20, 12, "agent-pr", "blocked-by-pipeline", "try-3")],
        comments={n: ["Waiting on pipeline bug #77."] for n in ("10", "11", "20")},
    )
    result, _ = _run(tmp_path, state)
    assert result.returncode == 0, result.stderr
    acts = _acts(result)
    freed = (("issue", 10, "attempt-3"), ("issue", 11, "attempt-3"), ("pr", 20, "try-3"))
    for kind, n, counter in freed:
        edit = f"gh {kind} edit {n} -R o/r --remove-label blocked-by-pipeline"
        assert f"{edit} --remove-label {counter}" in acts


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


def _started(result: subprocess.CompletedProcess[str]) -> list[str]:
    """Every agent run the pass started, as "mode #number", in dispatch order."""
    out = []
    for b in _builds(result):
        mode = b.split("mode=", 1)[1].split(" ", 1)[0]
        out.append(f"{mode} #{b.rsplit('number=', 1)[1]}")
    return out


def test_pipeline_bug_goes_first_after_a_deploy_fix(tmp_path: Path) -> None:
    # Everything ready starts, in the start list's order.
    result, _ = _run(tmp_path / "a", _state(_ready()))
    assert result.returncode == 0, result.stderr
    assert _started(result) == ["build #3", "build #4", "build #2", "build #5", "build #1"]

    result, _ = _run(tmp_path / "b", _state(_ready(_issue(6, "ready", "bug", "deploy-failure"))))
    assert result.returncode == 0, result.stderr
    assert _started(result)[:2] == ["build #6", "build #3"]


def test_pipeline_bug_starts_while_the_lane_is_parked(tmp_path: Path) -> None:
    parked = [_pr(20, 1, "agent-pr", "needs-human")]
    result, _ = _run(tmp_path / "a", _state(_ready(), prs=parked))
    assert result.returncode == 0, result.stderr
    assert _started(result)[0] == "build #3"

    # Parking is per item now: the PR waiting on Eddie holds back only its own issue, #1.
    without = [i for i in _ready() if i["number"] not in (3, 4)]
    result, _ = _run(tmp_path / "b", _state(without, prs=parked))
    assert result.returncode == 0, result.stderr
    assert _started(result) == ["build #2", "build #5"]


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
    # Both start, the deploy fix first.
    result, _ = _run(tmp_path, _state(_reply(_issue(6, "ready", "bug", "deploy-failure"))))
    assert result.returncode == 0, result.stderr
    assert _started(result) == ["build #6", "human #8"]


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
        "conclusion": "failure",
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
    assert "=== https://x/runs/500 (completed, failure), job work" in text
    assert "=== https://x/runs/500 (completed, failure), job publish" in text
    assert "publish report line 199" in text
    assert "publish report line 149" not in text  # each job is capped on its own
    assert "brief should not be read" not in text


def _capped_runs(*runs: tuple[int, str, str | None]) -> dict[str, Any]:
    """A capped build of #1 whose last agent runs are (id, status, conclusion), newest first."""
    state = _state([_issue(1, "ready", "kind:chunk", "attempt-1", "attempt-2", "attempt-3")])
    state["runs"]["agent.yml"] = [
        {
            "databaseId": rid,
            "displayTitle": "Agent build #1",
            "url": f"https://x/runs/{rid}",
            "status": status,
            "conclusion": conclusion,
            "event": "workflow_dispatch",
        }
        for rid, status, conclusion in runs
    ]
    return state


def test_capped_run_header_shows_status_and_conclusion(tmp_path: Path) -> None:
    # Without them a bug filed against a cancelled run read like one against a failure.
    state = _capped_runs((502, "completed", "cancelled"), (501, "completed", "failure"))
    state["run_jobs"] = {"501": [{"databaseId": 61, "name": "work", "conclusion": "failure"}]}
    state["job_logs"] = {"61": "work: boom\n"}
    logs = tmp_path / "bug-logs.txt"
    result, _ = _run(tmp_path, state, FAKE_BUG_LOGS=str(logs))
    assert result.returncode == 10, result.stderr
    text = logs.read_text()
    assert "=== https://x/runs/502 (completed, cancelled; last 50 lines" in text
    assert "=== https://x/runs/501 (completed, failure), job work (last 50 lines" in text


def test_capped_run_still_in_flight_files_no_bug(tmp_path: Path) -> None:
    # #357's bug was filed while its last run was still going: the run had handed back
    # (publish done, so it no longer holds its item) but hadn't completed. --log-failed had
    # nothing to show, and the empty bug paused every build. The run wakes us when it ends.
    state = _capped_runs((503, "in_progress", None), (502, "completed", "failure"))
    state["run_jobs"] = {
        "503": [
            {"databaseId": 71, "name": "work", "status": "completed", "conclusion": "failure"},
            {"databaseId": 72, "name": "publish", "status": "completed", "conclusion": "success"},
        ]
    }
    args = tmp_path / "bug-args.jsonl"
    result, _ = _run(tmp_path, state, FAKE_BUG_ARGS=str(args))
    assert result.returncode == 0, result.stderr
    assert not args.exists() or _bug_calls(args) == []
    assert "#1: the build agent hit its cap, but run 503 is still in_progress" in result.stdout
    assert "waits on pipeline bug" not in result.stdout


def _bug_calls(path: Path) -> list[list[str]]:
    """pipeline_bug.py's argument lists, filing calls only."""
    calls = [json.loads(ln) for ln in path.read_text().splitlines()]
    return [c for c in calls if "--open-steps" not in c]


def _arg(call: list[str], name: str) -> str:
    return call[call.index(name) + 1]


def test_capped_runs_share_one_bug_per_mode(tmp_path: Path) -> None:
    # Ten items failing the same way are one pipeline fault, so they share one signature:
    # the mode, with no item number. Each item is passed as related, to wait on that bug.
    capped = ("ready", "kind:chunk", "attempt-1", "attempt-2", "attempt-3")
    args = tmp_path / "bug-args.jsonl"
    result, _ = _run(
        tmp_path, _state([_issue(1, *capped), _issue(2, *capped)]), FAKE_BUG_ARGS=str(args)
    )
    assert result.returncode == 10, result.stderr
    calls = _bug_calls(args)
    assert [_arg(c, "--related") for c in calls] == ["1", "2"]
    assert {_arg(c, "--step") for c in calls} == {"agent-build"}
    errors = {Path(_arg(c, "--error-file")).read_text() for c in calls}
    assert errors == {"run ended without a result 3 times\n"}


def test_capped_mode_pauses_the_rest_of_the_pass(tmp_path: Path) -> None:
    # The bug filed for #1 pauses builds at once: #2 doesn't start a build that would
    # most likely end the same way.
    capped = _issue(1, "ready", "kind:chunk", "attempt-1", "attempt-2", "attempt-3")
    result, _ = _run(tmp_path, _state([capped, _issue(2, "ready", "kind:chunk")]))
    assert result.returncode == 10, result.stderr
    assert _started(result) == []
    assert "#2: build runs are paused" in result.stdout


def _paused_state() -> dict[str, Any]:
    green = _green_prs((20, 1), (21, 3))
    issues = [
        _issue(1, "kind:chunk"),
        _issue(3, "pipeline", "bug"),
        _issue(10, "ready", "kind:chunk"),
        _issue(11, "ready", "pipeline", "bug"),
    ]
    state = _state(issues, prs=green["prs"])
    state["runs"]["ci.yml"] = green["ci"]
    return state


def test_open_mode_bug_pauses_that_mode_only(tmp_path: Path) -> None:
    # An open agent-review bug stops reviews for every ordinary PR, but builds go on.
    result, _ = _run(tmp_path, _paused_state(), FAKE_OPEN_STEPS="agent-review\n")
    assert result.returncode == 0, result.stderr
    started = _started(result)
    assert "review #20" not in started
    assert "build #10" in started
    assert "PR #20: review runs are paused" in result.stdout
    # No try-N either: the paused review didn't use one of its tries.
    assert "gh pr edit 20 -R o/r --add-label try-1" not in _acts(result)


def test_paused_review_still_reviews_a_pipeline_fix(tmp_path: Path) -> None:
    # PR #21 fixes pipeline bug #3. Pausing it too would leave the pipeline unable to fix
    # the very fault that paused reviews.
    result, _ = _run(tmp_path, _paused_state(), FAKE_OPEN_STEPS="agent-review\n")
    assert result.returncode == 0, result.stderr
    assert "review #21" in _started(result)


def test_paused_build_still_builds_a_pipeline_issue(tmp_path: Path) -> None:
    result, _ = _run(tmp_path, _paused_state(), FAKE_OPEN_STEPS="agent-build\n")
    assert result.returncode == 0, result.stderr
    started = _started(result)
    assert "build #11" in started
    assert "build #10" not in started
    assert "#10: build runs are paused" in result.stdout
    assert not any(a.startswith("gh issue edit 10") for a in _acts(result))
    # Reviews aren't paused by a build bug.
    assert "review #20" in started


def test_item_capped_while_paused_joins_the_open_bug(tmp_path: Path) -> None:
    # An item already at its cap still joins the open bug, so it's labelled
    # blocked-by-pipeline and gets fresh tries when the bug closes.
    capped = _issue(1, "ready", "kind:chunk", "attempt-1", "attempt-2", "attempt-3")
    args = tmp_path / "bug-args.jsonl"
    result, _ = _run(
        tmp_path, _state([capped]), FAKE_OPEN_STEPS="agent-build\n", FAKE_BUG_ARGS=str(args)
    )
    assert result.returncode == 10, result.stderr
    calls = _bug_calls(args)
    assert [(_arg(c, "--step"), _arg(c, "--related")) for c in calls] == [("agent-build", "1")]


TRIES = ("try-1", "try-2", "try-3")


def test_capped_human_run_keeps_its_reply_through_the_bug(tmp_path: Path) -> None:
    # Pass 1: the human run is at its cap. It joins the bug and keeps human-reply, or
    # Eddie's unread reply would be lost once the bug's release clears the tries.
    args = tmp_path / "bug-args.jsonl"
    capped = _issue(8, "human-task", "needs-human", "human-reply", *TRIES)
    result, _ = _run(tmp_path / "a", _state([capped]), FAKE_BUG_ARGS=str(args))
    assert result.returncode == 10, result.stderr
    assert [(_arg(c, "--step"), _arg(c, "--related")) for c in _bug_calls(args)] == [
        ("agent-human", "8")
    ]
    assert CLEAR_REPLY not in _acts(result)
    assert HUMAN_RUN not in _acts(result)

    # Pass 2: the bug closed, so the item is released with fresh tries.
    waiting = _issue(8, "human-task", "needs-human", "human-reply", "blocked-by-pipeline", *TRIES)
    state = _state(
        [waiting, _issue(77, "pipeline", "bug", state="CLOSED")],
        comments={"8": ["Waiting on pipeline bug #77."]},
    )
    result, _ = _run(tmp_path / "b", state)
    assert result.returncode in (0, 10), result.stderr
    release = "gh issue edit 8 -R o/r --remove-label blocked-by-pipeline"
    assert f"{release} --remove-label try-1 --remove-label try-2 --remove-label try-3" in _acts(
        result
    )

    # Pass 3: the reply is still unread, so the human run starts again.
    result, _ = _run(tmp_path / "c", _state(_reply()))
    assert result.returncode == 0, result.stderr
    assert _started(result) == ["human #8"]


def test_capped_human_run_joins_the_bug_while_paused(tmp_path: Path) -> None:
    # At try-3 while agent-human is paused, it joins the open bug instead of waiting. If it
    # waited, its next run after the fix would hit the cap and reopen the bug at once.
    args = tmp_path / "bug-args.jsonl"
    capped = _issue(8, "human-task", "needs-human", "human-reply", *TRIES)
    result, _ = _run(
        tmp_path, _state([capped]), FAKE_OPEN_STEPS="agent-human\n", FAKE_BUG_ARGS=str(args)
    )
    assert result.returncode == 10, result.stderr
    assert [_arg(c, "--related") for c in _bug_calls(args)] == ["8"]
    assert "human runs are paused" not in result.stdout
    assert CLEAR_REPLY not in _acts(result)


def test_paused_human_run_keeps_its_reply(tmp_path: Path) -> None:
    result, _ = _run(tmp_path, _state(_reply()), FAKE_OPEN_STEPS="agent-human\n")
    assert result.returncode == 0, result.stderr
    assert "#8: human runs are paused" in result.stdout
    assert _acts(result) == []


# --- an agent PR's step, read from the snapshot ------------------------------------------


def _green(sha: str) -> dict[str, Any]:
    return {
        "headSha": sha,
        "status": "completed",
        "conclusion": "success",
        "event": "push",
        "databaseId": 70,
        "startedAt": "2026-11-29T10:00:00Z",
    }


def test_green_pr_gets_a_review(tmp_path: Path) -> None:
    state = _state([_issue(1, "ready", "kind:chunk")], prs=[_pr(20, 1, "agent-pr", "try-1")])
    state["runs"]["ci.yml"] = [_green("sha20")]
    result, calls = _run(tmp_path, state)
    assert result.returncode == 0, result.stderr
    acts = _acts(result)
    assert "gh pr edit 20 -R o/r --add-label try-2" in acts
    assert "gh workflow run agent.yml -R o/r --ref staging -f mode=review -f number=20" in acts
    # CI, the review status and the try count all came from the snapshot.
    assert not any(c.startswith(("pr view", "api repos/o/r/commits")) for c in calls), calls
    assert not any("--commit" in c for c in calls), calls


def test_rejected_pr_gets_a_fix_round(tmp_path: Path) -> None:
    state = _state([_issue(1, "ready", "kind:chunk")], prs=[_pr(20, 1, "agent-pr")])
    state["runs"]["ci.yml"] = [_green("sha20")]
    state["statuses"] = {
        "sha20": [
            {"context": "agent-review", "state": "failure"},
            {"context": "agent-review", "state": "success"},
        ]
    }
    result, _ = _run(tmp_path, state)
    assert result.returncode == 0, result.stderr
    acts = _acts(result)
    assert "gh pr edit 20 -R o/r --add-label fix-1" in acts
    assert "gh workflow run agent.yml -R o/r --ref staging -f mode=fix -f number=20" in acts


def test_pr_whose_ci_run_is_not_listed_is_looked_up(tmp_path: Path) -> None:
    # The snapshot lists only the latest CI runs; an older head's run is fetched on its own.
    state = _state([], prs=[_pr(20, 1, "agent-pr")])
    result, calls = _run(tmp_path, state)
    # No run for the head at all, so CI starts. Its wake job brings us back: no polling.
    assert result.returncode == 0, result.stderr
    assert any(c.startswith("run list") and "--commit sha20" in c for c in calls), calls
    assert "gh workflow run ci.yml -R o/r --ref claude/issue-1" in _acts(result)


def test_open_dependency_holds_a_build(tmp_path: Path) -> None:
    blocked = _issue(2, "ready", "kind:chunk")
    blocked["body"] = "Depends on #1"
    state = _state([_issue(1), blocked])
    result, _ = _run(tmp_path, state)
    assert result.returncode == 0, result.stderr
    assert _builds(result) == []

    state = _state([blocked])  # #1 closed, so it's no longer in the open issues
    result, _ = _run(tmp_path / "b", state)
    assert result.returncode == 0, result.stderr
    assert _built(result) == "2"


def test_pr_without_head_statuses_reads_them_for_the_head(tmp_path: Path) -> None:
    # The snapshot couldn't tie the branch's tip to the head, so the approval it might have
    # carried is ignored and the head's own statuses decide: here, none, so a review.
    state = _state([], prs=[_pr(20, 1, "agent-pr")])
    state["runs"]["ci.yml"] = [_green("sha20")]
    state["statuses"] = {"sha20": []}
    state["tip_mismatch"] = True
    result, calls = _run(tmp_path, state)
    assert result.returncode == 0, result.stderr
    assert "api repos/o/r/commits/sha20/statuses --jq" in " ".join(calls)
    assert "gh workflow run agent.yml -R o/r --ref staging -f mode=review -f number=20" in _acts(
        result
    )


# --- the start list: everything ready, up to the cap ------------------------------------------


def _in_flight(state: dict[str, Any], *runs: tuple[str, int]) -> None:
    """Agent runs already in flight, as the snapshot lists them."""
    state["runs"]["agent.yml"] = [
        {
            "databaseId": 900 + i,
            "displayTitle": f"Agent {mode} #{n}",
            "status": "in_progress",
            "event": "workflow_dispatch",
        }
        for i, (mode, n) in enumerate(runs)
    ]


def test_hold_is_given_the_runs_in_flight(tmp_path: Path) -> None:
    # hold.py holds work already running when a priority issue starts, so it needs them.
    state = _state([_issue(16, "ready", "in-progress")], prs=[_pr(20, 17, "agent-pr")])
    _in_flight(state, ("build", 16), ("review", 20), ("build", 16))
    seen = tmp_path / "seen"
    result, _ = _run(tmp_path / "a", state, FAKE_HOLD_SEEN=str(seen))
    assert result.returncode == 0, result.stderr
    assert seen.read_text() == "16 20"


def test_holding_starts_only_the_priority_issue(tmp_path: Path) -> None:
    # While #91 holds, held work and ordinary builds wait, even with room to run them.
    issues = [
        _issue(91, "ready", "eddie", "priority"),
        _issue(16, "ready", "kind:chunk", "held"),
        _issue(18, "ready", "kind:chunk"),
    ]
    green = _green_prs((20, 17), labels=("held",))
    state = _state(issues, prs=green["prs"])
    state["runs"]["ci.yml"] = green["ci"]
    result, _ = _run(tmp_path, state, FAKE_HOLDING="91")
    assert result.returncode == 0, result.stderr
    assert _started(result) == ["build #91"]


def _green_prs(*pairs: tuple[int, int], labels: tuple[str, ...] = ()) -> dict[str, Any]:
    """Agent PRs (number, issue) with green CI and no review yet, plus their CI runs."""
    prs = [_pr(n, issue, "agent-pr", *labels) for n, issue in pairs]
    return {"prs": prs, "ci": [{**_green(f"sha{n}"), "databaseId": 70 + n} for n, _ in pairs]}


def test_starts_reviews_and_builds_together(tmp_path: Path) -> None:
    green = _green_prs((20, 1), (21, 2), (22, 3))
    issues = [_issue(10, "ready", "kind:chunk"), _issue(11, "ready", "kind:chunk")]
    state = _state(issues, prs=green["prs"])
    state["runs"]["ci.yml"] = green["ci"]
    result, _ = _run(tmp_path, state)
    assert result.returncode == 0, result.stderr
    assert _started(result) == ["review #20", "review #21", "review #22", "build #10", "build #11"]


def test_cap_of_ten(tmp_path: Path) -> None:
    # Ten urgent items and two ordinary builds: the cap stops it at ten, and the builds,
    # last in the list, wait.
    eddie = _green_prs((20, 101), (21, 102), (22, 103), (23, 104), labels=("eddie-new",))
    issues = [
        _issue(30, "ready", "bug", "deploy-failure"),
        *[_issue(n, "ready", "pipeline", "bug") for n in (31, 32, 33)],
        *[_issue(n, "ready", "priority", "eddie") for n in (34, 35)],
        *[_issue(n, "ready", "kind:chunk") for n in (40, 41)],
    ]
    state = _state(issues, prs=eddie["prs"])
    result, _ = _run(tmp_path, state)
    assert result.returncode == 0, result.stderr
    started = _started(result)
    assert len(started) == 10, started
    assert "build #40" not in started and "build #41" not in started
    assert "#40 waits for a free run" in result.stdout


def test_ordinary_work_leaves_the_reserve_free(tmp_path: Path) -> None:
    state = _state([_issue(n, "ready", "kind:chunk") for n in range(40, 52)])
    result, _ = _run(tmp_path, state)
    assert result.returncode == 0, result.stderr
    assert len(_started(result)) == 8


def test_urgent_reserve(tmp_path: Path) -> None:
    # Eight builds in flight fill the ordinary slots, but a deploy fix still starts.
    state = _state([_issue(6, "ready", "bug", "deploy-failure"), _issue(40, "ready", "kind:chunk")])
    _in_flight(state, *[("build", n) for n in range(50, 58)])
    result, _ = _run(tmp_path, state)
    assert result.returncode == 0, result.stderr
    assert _started(result) == ["build #6"]


def test_cap_overridden_from_env(tmp_path: Path) -> None:
    state = _state([_issue(n, "ready", "pipeline", "bug") for n in range(40, 45)])
    result, _ = _run(tmp_path, state, MAX_RUNS="3")
    assert result.returncode == 0, result.stderr
    assert _started(result) == ["build #40", "build #41", "build #42"]


def test_no_double_dispatch_in_pass(tmp_path: Path) -> None:
    # Behind staging and unreviewed: the rebase goes first, and the review waits for the
    # new head. The PR's own issue is ready too, and isn't built again.
    green = _green_prs((20, 1), labels=("eddie-new",))
    green["prs"][0]["mergeable"] = "CONFLICTING"
    state = _state([_issue(1, "ready", "kind:chunk")], prs=green["prs"])
    state["runs"]["ci.yml"] = green["ci"]
    result, _ = _run(tmp_path, state)
    assert result.returncode == 0, result.stderr
    assert _started(result) == ["rebase #20"]


def test_running_item_not_restarted(tmp_path: Path) -> None:
    green = _green_prs((20, 1))
    state = _state([_issue(5, "ready", "kind:chunk", "in-progress", "attempt-1")], prs=green["prs"])
    state["runs"]["ci.yml"] = green["ci"]
    _in_flight(state, ("build", 5), ("review", 20))
    result, _ = _run(tmp_path, state)
    assert result.returncode == 0, result.stderr
    assert _started(result) == []
    # Its run is live, so its in-progress label isn't taken for a dead run's.
    assert "gh issue edit 5 -R o/r --remove-label in-progress" not in _acts(result)
    assert "nothing to do; 2 run(s) in flight" in result.stdout


def test_long_build_keeps_its_run_after_many_shorter_ones(tmp_path: Path) -> None:
    # Sixty reviews finished after #5's build started. It is still running, so it keeps its
    # in-progress label and isn't built a second time.
    state = _state([_issue(5, "ready", "kind:chunk", "in-progress", "attempt-1")])
    done = [
        {
            "databaseId": 100 + n,
            "displayTitle": f"Agent review #{n}",
            "status": "completed",
            "conclusion": "success",
            "event": "workflow_dispatch",
            "updatedAt": "2026-11-29T09:00:00Z",
        }
        for n in range(200, 260)
    ]
    long = {
        "databaseId": 99,
        "displayTitle": "Agent build #5",
        "status": "in_progress",
        "event": "workflow_dispatch",
    }
    state["runs"]["agent.yml"] = [*done, long]
    result, _ = _run(tmp_path, state)
    assert result.returncode == 0, result.stderr
    assert _started(result) == []
    assert "gh issue edit 5 -R o/r --remove-label in-progress" not in _acts(result)


def test_full_page_of_runs_starts_nothing(tmp_path: Path) -> None:
    # A full page of queued runs may hide more, and a build whose run is hidden would lose
    # its in-progress label and be built again. So nothing starts and nothing is freed.
    issues = [_issue(5, "ready", "kind:chunk", "in-progress"), _issue(6, "ready", "pipeline")]
    state = _state(issues)
    state["runs"]["agent.yml"] = [
        {
            "databaseId": 1000 + n,
            "displayTitle": f"Agent review #{300 + n}",
            "status": "queued",
            "event": "workflow_dispatch",
        }
        for n in range(100)
    ]
    result, _ = _run(tmp_path, state)
    assert result.returncode == 0, result.stderr
    assert "couldn't list every agent run in flight" in result.stdout
    assert _started(result) == []
    assert "gh issue edit 5 -R o/r --remove-label in-progress" not in _acts(result)


def test_starts_keep_budget_back_for_runs_in_flight(tmp_path: Path) -> None:
    # Each run in flight needs about 30 calls to publish and hand back. With 300 left and
    # four in flight, a new start would leave them short, so none starts.
    state = _state([_issue(5, "ready", "kind:chunk"), _issue(6, "ready", "pipeline")])
    _in_flight(state, *[("build", n) for n in range(50, 54)])
    state["rate_remaining"] = 300
    result, _ = _run(tmp_path / "b", state)
    assert result.returncode == 0, result.stderr
    assert _started(result) == []
    assert "new runs need 320 (200 + 30 per run in flight)" in result.stdout

    # Each start this pass counts too. With 379 left, the fifth run (320 needed) and the
    # sixth (350) start, but not a seventh (380).
    state["rate_remaining"] = 379
    state["issues"].append(_issue(7, "ready", "kind:chunk"))
    result, _ = _run(tmp_path / "c", state)
    assert result.returncode == 0, result.stderr
    assert _started(result) == ["build #6", "build #5"]


def test_parking_is_per_item(tmp_path: Path) -> None:
    green = _green_prs((20, 1), (21, 2))
    green["prs"][0]["labels"].append({"name": "needs-human"})
    state = _state([_issue(5, "ready", "kind:chunk")], prs=green["prs"])
    state["runs"]["ci.yml"] = green["ci"]
    result, _ = _run(tmp_path, state)
    assert result.returncode == 0, result.stderr
    assert "PR #20 parked" in result.stdout
    assert _started(result) == ["review #21", "build #5"]


def test_dependency_gates_build(tmp_path: Path) -> None:
    blocked = _issue(2, "ready", "kind:chunk")
    blocked["body"] = "Depends on: #1"
    state = _state([_issue(1, "in-progress"), blocked, _issue(3, "ready", "kind:chunk")])
    result, _ = _run(tmp_path, state)
    assert result.returncode == 0, result.stderr
    assert _started(result) == ["build #3"]
    assert "#2 waits on #1" in result.stdout


def test_waiting_pr_does_not_hold_other_work(tmp_path: Path) -> None:
    # A PR waiting on GitHub's mergeability doesn't hold back the build, and the pass
    # still polls for it, whether or not anything started.
    pr = _pr(20, 1, "agent-pr")
    pr["mergeable"] = "UNKNOWN"
    state = _state([_issue(5, "ready", "kind:chunk")], prs=[pr])
    state["runs"]["ci.yml"] = [_green("sha20")]
    state["statuses"] = {"sha20": [{"context": "agent-review", "state": "success"}]}
    result, _ = _run(tmp_path, state)
    assert result.returncode == 11, result.stderr
    assert "PR #20: mergeability unknown" in result.stdout
    assert _started(result) == ["build #5"]

    state["issues"] = []
    result, _ = _run(tmp_path / "b", state)
    assert result.returncode == 11, result.stderr
    assert _started(result) == []


def test_no_double_dispatch_across_passes(tmp_path: Path) -> None:
    # The last pass started a build, and its run isn't listed yet. The labels it wrote are
    # fresh, so the item is taken as running: not freed, not counted again, not restarted.
    just = _issue(5, "ready", "kind:chunk", "in-progress", "attempt-1")
    just["updatedAt"] = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    result, _ = _run(tmp_path, _state([just]))
    # It may also be a run that died at once, and nothing else would wake us for it.
    assert result.returncode == 11, result.stderr
    assert _started(result) == []
    assert "gh issue edit 5 -R o/r --remove-label in-progress" not in _acts(result)

    # The same labels from a run that died long ago: freed and built again.
    just["updatedAt"] = "2026-01-01T00:00:00Z"
    result, _ = _run(tmp_path / "b", _state([just]))
    assert result.returncode == 0, result.stderr
    assert "gh issue edit 5 -R o/r --remove-label in-progress" in _acts(result)
    assert _started(result) == ["build #5"]


def test_reserve_boundary(tmp_path: Path) -> None:
    # Nine in flight: one urgent slot is left, so one of two pipeline bugs starts.
    state = _state([_issue(n, "ready", "pipeline", "bug") for n in (40, 41)])
    _in_flight(state, *[("build", n) for n in range(50, 59)])
    result, _ = _run(tmp_path, state)
    assert result.returncode == 0, result.stderr
    assert _started(result) == ["build #40"]


def test_caps_are_clamped(tmp_path: Path) -> None:
    urgent = [_issue(n, "ready", "pipeline", "bug") for n in range(40, 52)]
    for i, env in enumerate(({"MAX_RUNS": "50"}, {"MAX_RUNS": "abc"}, {"MAX_RUNS": "-1"})):
        result, _ = _run(tmp_path / str(i), _state(urgent), **env)
        assert result.returncode == 0, result.stderr
        assert len(_started(result)) == 10, env

    # The reserve is fixed: an env override can't hand urgent slots to ordinary work.
    ordinary = [_issue(n, "ready", "kind:chunk") for n in range(40, 52)]
    result, _ = _run(tmp_path / "r", _state(ordinary), URGENT_RESERVE="0")
    assert result.returncode == 0, result.stderr
    assert len(_started(result)) == 8


def test_filed_bug_looks_again_even_after_starting(tmp_path: Path) -> None:
    # The capped build files a pipeline bug, which only a new pass will start. #2 is
    # pipeline work, so the build pause that bug brings doesn't stop it.
    capped = _issue(1, "ready", "kind:chunk", "attempt-1", "attempt-2", "attempt-3")
    result, _ = _run(tmp_path, _state([capped, _issue(2, "ready", "pipeline", "bug")]))
    assert result.returncode == 10, result.stderr
    assert _started(result) == ["build #2"]


def _now_iso(offset: int = 0) -> str:
    return datetime.fromtimestamp(datetime.now(UTC).timestamp() + offset, UTC).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )


def test_fresh_pr_counts_as_running(tmp_path: Path) -> None:
    # A PR touched in the last 2 minutes may have a run that isn't listed yet: no step, and
    # the pass looks again soon instead of waiting for a wake-up that may never come.
    green = _green_prs((20, 1))
    green["prs"][0]["updatedAt"] = _now_iso()
    state = _state([], prs=green["prs"])
    state["runs"]["ci.yml"] = green["ci"]
    result, _ = _run(tmp_path, state)
    assert result.returncode == 11, result.stderr
    assert _started(result) == []
    assert "PR #20 changed in the last 2 minutes; leaving it for now" in result.stdout

    green["prs"][0]["updatedAt"] = "2026-01-01T00:00:00Z"
    result, _ = _run(tmp_path / "b", state)
    assert result.returncode == 0, result.stderr
    assert _started(result) == ["review #20"]


def _await_state(*listed: dict[str, Any]) -> dict[str, Any]:
    green = _green_prs((20, 1))
    state = _state([], prs=green["prs"])
    state["runs"]["ci.yml"] = green["ci"]
    state["runs"]["agent.yml"] = list(listed)
    return state


def _listed(title: str, created: str) -> dict[str, Any]:
    # Completed: a run that ended fast is still listed, and the snapshot skips it.
    return {
        "databaseId": 800,
        "displayTitle": title,
        "status": "completed",
        "event": "workflow_dispatch",
        "createdAt": created,
    }


def test_await_ignores_older_runs_with_the_same_title(tmp_path: Path) -> None:
    # Last round's review of #20 is listed, but it isn't the run this pass started.
    stale = _listed("Agent review #20", "2026-11-29T00:00:00Z")
    result, calls = _run(tmp_path, _await_state(stale), AWAIT_POLLS="2", AWAIT_SLEEP="0")
    assert _started(result) == ["review #20"]
    assert "didn't show up" in result.stdout
    assert sum("displayTitle,createdAt" in c for c in calls) == 2

    # A run created during the pass counts, even one that has already failed.
    new = _listed("Agent review #20", _now_iso(5))
    result, calls = _run(tmp_path / "b", _await_state(new), AWAIT_POLLS="2", AWAIT_SLEEP="0")
    assert result.returncode == 0, result.stderr
    assert "didn't show up" not in result.stdout
    assert sum("displayTitle,createdAt" in c for c in calls) == 1


def test_await_timeout_exits_zero(tmp_path: Path) -> None:
    # Unknown mergeability would poll, but a run that never showed up must not be started
    # again by a quick next pass: hand over to the run's own wake-up or the cron.
    state = _await_state()
    waiting = _pr(21, 2, "agent-pr")
    waiting["mergeable"] = "UNKNOWN"
    state["prs"].append(waiting)
    state["runs"]["ci.yml"].append({**_green("sha21"), "databaseId": 91})
    state["statuses"] = {"sha21": [{"context": "agent-review", "state": "success"}]}
    result, _ = _run(tmp_path, state, AWAIT_POLLS="2", AWAIT_SLEEP="0")
    assert result.returncode == 0, result.stderr
    assert _started(result) == ["review #20"]
    assert "didn't show up" in result.stdout


def test_hand_back_update_is_not_fresh(tmp_path: Path) -> None:
    # The fix run's hand-back touched the PR 30 s ago and then completed: that change is
    # the run's own, so the PR takes its next step now instead of polling for 2 minutes.
    green = _green_prs((20, 1))
    green["prs"][0]["updatedAt"] = _now_iso(-30)
    state = _state([], prs=green["prs"])
    state["runs"]["ci.yml"] = green["ci"]
    done = {**_listed("Agent fix #20", _now_iso(-600)), "updatedAt": _now_iso(-5)}
    state["runs"]["agent.yml"] = [done]
    result, _ = _run(tmp_path, state)
    assert result.returncode == 0, result.stderr
    assert _started(result) == ["review #20"]


def test_fresh_verify_is_left(tmp_path: Path) -> None:
    # A verify dispatched by the last pass adds only try-N, and its run may not be listed.
    fresh = _issue(7, "verifying", "try-1")
    fresh["updatedAt"] = _now_iso()
    result, _ = _run(tmp_path, _state([fresh]))
    assert result.returncode == 11, result.stderr
    assert _started(result) == []

    fresh["updatedAt"] = "2026-01-01T00:00:00Z"
    result, _ = _run(tmp_path / "b", _state([fresh]))
    assert result.returncode == 0, result.stderr
    assert _started(result) == ["verify #7"]


# --- merges: one at a time, on top of the current staging --------------------------------


def _approved(
    *pairs: tuple[int, int], issues: list[dict[str, Any]] | None = None
) -> dict[str, Any]:
    """Agent PRs (number, issue) that are green, approved and mergeable."""
    green = _green_prs(*pairs)
    state = _state(issues or [], prs=green["prs"])
    state["runs"]["ci.yml"] = green["ci"]
    state["statuses"] = {
        f"sha{n}": [{"context": "agent-review", "state": "success"}] for n, _ in pairs
    }
    return state


def _merged(result: subprocess.CompletedProcess[str]) -> list[str]:
    return [a.split()[3] for a in _acts(result) if a.startswith("gh pr merge")]


def _undeployed(state: dict[str, Any], *prs: int) -> None:
    """Agent PRs merged into staging since the last successful deploy."""
    state["prs"] += [_pr(n, 100 + n, "agent-pr", state="MERGED") for n in prs]
    state["git"] = {"merges": [f"m{n} PR {n} (#{n})" for n in prs]}


def _rebase(pr: int) -> str:
    return f"gh workflow run rebase.yml -R o/r --ref staging -f pr={pr} -f head=sha{pr}"


DEPLOY = "gh workflow run deploy-staging.yml -R o/r --ref staging"


def test_merge_needs_only_the_plain_budget_floor(tmp_path: Path) -> None:
    # 300 left with four runs in flight is too little to start a run, but a merge only
    # needs the plain floor of 200.
    state = _approved((40, 4))
    _in_flight(state, *[("build", n) for n in range(50, 54)])
    state["rate_remaining"] = 300
    result, _ = _run(tmp_path, state)
    assert result.returncode == 0, result.stderr
    assert _merged(result) == ["40"]


def _bug(n: int, step: str, *labels: str) -> dict[str, Any]:
    """An open pipeline bug for a step, with an earlier marker from its logs to ignore."""
    bug = _issue(n, "pipeline", "bug", *labels)
    bug["body"] = (
        "Evidence:\n<!-- pipeline-failure: other-step:old -->\n\n"
        f"<!-- pipeline-failure: {step}:{step}: it failed -->"
    )
    return bug


COLLECT = "python3 collect-followups.py"


def test_merging_a_steps_own_fix_runs_that_step(tmp_path: Path) -> None:
    # #7 is collect-followups' own bug. If its fix's merge skipped the step, the fix would
    # never be tested by its own merge, and that PR's follow-ups would be lost for good.
    state = _approved((41, 7), issues=[_bug(7, "collect-followups", "ready")])
    result, _ = _run(tmp_path, state, FAKE_OPEN_STEPS="collect-followups\n")
    assert result.returncode == 0, result.stderr
    assert _merged(result) == ["41"]
    acts = _acts(result)
    verifying = "gh issue edit 7 -R o/r --add-label verifying --remove-label ready"
    assert f"{COLLECT} 41" in acts, result.stdout
    # Labelled first, so a failure now reopens the bug instead of being filed as a repeat.
    assert acts.index(verifying) < acts.index(f"{COLLECT} 41")
    assert "not collecting follow-ups" not in result.stdout


def test_other_merges_skip_a_step_with_an_open_bug(tmp_path: Path) -> None:
    # #8 is another step's bug, and #3 is ordinary work. Neither merge tests the fix.
    for pr, issue in ((41, 8), (42, 3)):
        issues = [_bug(7, "collect-followups", "ready"), _bug(8, "release-email", "ready")]
        state = _approved((pr, issue), issues=[*issues, _issue(3, "kind:chunk")])
        result, _ = _run(tmp_path / str(pr), state, FAKE_OPEN_STEPS="collect-followups\n")
        assert result.returncode == 0, result.stderr
        assert _merged(result) == [str(pr)]
        assert f"{COLLECT} {pr}" not in _acts(result)
        assert f"not collecting follow-ups from #{pr}" in result.stdout
        # Marked, so a later pass collects them once the step works again.
        assert PENDING.format(pr=pr) in _acts(result)


PENDING = "gh pr edit {pr} -R o/r --add-label followups-pending"
UNPEND = "gh pr edit {pr} -R o/r --remove-label followups-pending"


def _pending(*issues: dict[str, Any]) -> dict[str, Any]:
    """Nothing to merge, and merged PRs #50 and #51 whose merge skipped their follow-ups."""
    state = _state(list(issues))
    pending = ("agent-pr", "followups-pending")
    state["prs"] = [_pr(n, 100 + n, *pending, state="MERGED") for n in (50, 51)]
    state["prs"].append(_pr(52, 152, "agent-pr", state="MERGED"))  # collected at its merge
    return state


def test_skipped_follow_ups_are_collected_once_the_step_is_clear(tmp_path: Path) -> None:
    # #160's follow-ups were lost because nothing ever came back for a skipped merge.
    result, _ = _run(tmp_path, _pending())
    assert result.returncode == 0, result.stderr
    acts = _acts(result)
    for pr in (50, 51):
        assert f"{COLLECT} {pr}" in acts, result.stdout
        # The mark comes off only after the collection worked.
        assert acts.index(f"{COLLECT} {pr}") < acts.index(UNPEND.format(pr=pr))
    assert f"{COLLECT} 52" not in acts


def test_follow_ups_of_an_old_merge_are_still_collected(tmp_path: Path) -> None:
    # #50 merged before the newest 100 merged PRs, so the snapshot's merged_prs no longer
    # has it. The catch-up has to find it anyway, or its follow-ups are lost for good.
    state = _pending()
    state["prs"] = [p for p in state["prs"] if p["number"] != 51]
    state["prs"] += [_pr(n, 1000 + n, "agent-pr", state="MERGED") for n in range(100, 200)]
    result, _ = _run(tmp_path, state)
    assert result.returncode == 0, result.stderr
    acts = _acts(result)
    assert f"{COLLECT} 50" in acts, result.stdout
    assert UNPEND.format(pr=50) in acts


def test_catch_up_stops_at_the_first_failed_collection(tmp_path: Path) -> None:
    # A failure files the step's bug, and the rest wait for its fix: collecting them now
    # would only fail again, each one filing a repeat of the same bug.
    bug_args = tmp_path / "bug-args"
    result, _ = _run(tmp_path, _pending(), FAKE_COLLECT_FAIL="50", FAKE_BUG_ARGS=str(bug_args))
    assert result.returncode == 0, result.stderr
    acts = _acts(result)
    assert f"{COLLECT} 50" in acts, result.stdout
    assert f"{COLLECT} 51" not in acts
    # Neither mark comes off, so a later pass collects both.
    assert not [a for a in acts if "--remove-label followups-pending" in a]
    assert "couldn't collect follow-ups from #50" in result.stdout
    filed = [json.loads(ln) for ln in bug_args.read_text().splitlines()]
    assert [a[a.index("--step") + 1] for a in filed if "--step" in a] == ["collect-followups"]


def test_pending_follow_ups_wait_out_a_staging_deploy(tmp_path: Path) -> None:
    # The header promises no bug filing while a deploy is in flight, and a failed
    # collection files one, so the catch-up waits. The deploy wakes the next pass.
    for status in ("in_progress", "queued"):
        state = _pending()
        _deploy_running(state, status)
        bug_args = tmp_path / status / "bug-args"
        result, _ = _run(
            tmp_path / status, state, FAKE_COLLECT_FAIL="50", FAKE_BUG_ARGS=str(bug_args)
        )
        assert result.returncode == 0, result.stderr
        assert not [a for a in _acts(result) if COLLECT in a or "followups-pending" in a]
        assert "pending follow-ups wait for it" in result.stdout
        assert "--step" not in bug_args.read_text()  # read the open bugs, filed none


def test_skipped_follow_ups_wait_while_the_step_is_broken(tmp_path: Path) -> None:
    # Its fix's merge is the one that tests the step; until then, the marks stay.
    state = _pending(_bug(7, "collect-followups", "ready"))
    result, _ = _run(tmp_path, state, FAKE_OPEN_STEPS="collect-followups\n")
    assert result.returncode == 0, result.stderr
    assert not [a for a in _acts(result) if COLLECT in a or "followups-pending" in a]


def test_merge_collects_follow_ups_when_no_bug_is_open(tmp_path: Path) -> None:
    result, _ = _run(tmp_path, _approved((42, 3), issues=[_issue(3, "kind:chunk")]))
    assert result.returncode == 0, result.stderr
    assert f"{COLLECT} 42" in _acts(result)


def test_a_failed_collection_at_merge_marks_the_pr(tmp_path: Path) -> None:
    state = _approved((42, 3), issues=[_issue(3, "kind:chunk")])
    bug_args = tmp_path / "bug-args"
    result, _ = _run(tmp_path, state, FAKE_COLLECT_FAIL="42", FAKE_BUG_ARGS=str(bug_args))
    assert result.returncode == 0, result.stderr
    assert _merged(result) == ["42"]  # the merge stands, and its deploy still goes out
    acts = _acts(result)
    assert acts.index(f"{COLLECT} 42") < acts.index(PENDING.format(pr=42))
    assert DEPLOY in acts
    assert "HTTP 502 for #42" in result.stderr  # what the collector said reaches the log
    assert "collect-followups" in bug_args.read_text()


def test_merge_oldest_ready_only(tmp_path: Path) -> None:
    state = _approved((21, 2), (22, 3))
    state["prs"].insert(0, _pr(20, 1, "agent-pr", "held"))  # older, but held
    result, _ = _run(tmp_path, state)
    assert result.returncode == 0, result.stderr
    assert _merged(result) == ["21"]
    acts = _acts(result)
    assert any("--match-head-commit sha21" in a for a in acts), acts
    assert "gh issue edit 2 -R o/r --add-label verifying --remove-label ready" in acts
    assert DEPLOY in acts


def test_no_merge_at_ten_undeployed(tmp_path: Path) -> None:
    state = _approved((40, 4))
    _undeployed(state, *range(20, 30))
    result, _ = _run(tmp_path, state)
    assert result.returncode == 0, result.stderr
    assert _merged(result) == []
    assert "10 merged PRs wait for a deploy" in result.stdout

    # Nine is still under the cap.
    state = _approved((40, 4))
    _undeployed(state, *range(20, 29))
    result, _ = _run(tmp_path / "b", state)
    assert result.returncode == 0, result.stderr
    assert _merged(result) == ["40"]


def test_undeployed_counts_only_agent_prs_that_ship(tmp_path: Path) -> None:
    # Eddie's own PRs aren't counted, nor docs-only merges, which never deploy.
    state = _approved((40, 4))
    _undeployed(state, *range(20, 29))
    state["prs"].append({**_pr(30, 130, state="MERGED"), "headRefName": "eddie/tweak"})
    state["git"]["merges"] += ["m30 Merge pull request #30 from o/eddie/tweak", "m31 Plan (#31)"]
    state["prs"].append(_pr(31, 131, "agent-pr", state="MERGED"))
    state["git"]["merge_files"] = {"m31": ["docs/plans/m2.md", "docs/plans/m2.issues.json"]}
    result, _ = _run(tmp_path, state)
    assert result.returncode == 0, result.stderr
    assert _merged(result) == ["40"]


def test_undeployed_counts_prs_it_cannot_place(tmp_path: Path) -> None:
    # Only merge_pr writes "(#N)", so those always count, even past the snapshot's 100
    # merged PRs. A hand merge of a PR the snapshot doesn't know counts too.
    state = _approved((40, 4))
    _undeployed(state, *range(20, 28))
    state["git"]["merges"] += ["m5 Old PR (#5)", "m6 Merge pull request #6 from o/claude/issue-1"]
    result, _ = _run(tmp_path, state)
    assert result.returncode == 0, result.stderr
    assert _merged(result) == []
    assert "10 merged PRs wait for a deploy" in result.stdout


def test_undeployed_migration_holds_the_queue(tmp_path: Path) -> None:
    # A merged migration that hasn't deployed yet must go out on its own.
    state = _approved((40, 4))
    _undeployed(state, 20)
    state["git"]["merge_files"] = {"m20": ["ledger/migrations/0002_rules.py"]}
    result, _ = _run(tmp_path, state)
    assert result.returncode == 0, result.stderr
    assert _merged(result) == []
    assert "a merged migration waits to deploy on its own" in result.stdout


def test_migration_with_an_odd_name_is_still_a_migration(tmp_path: Path) -> None:
    # git quotes a non-ASCII path, which would hide where it starts.
    name = "migrations/0002_caf\u00e9.py"
    state = _approved((40, 4))
    _undeployed(state, 20)
    state["git"]["merge_files"] = {"m20": [name]}
    result, _ = _run(tmp_path / "queued", state)
    assert result.returncode == 0, result.stderr
    assert _merged(result) == []
    assert "a merged migration waits to deploy on its own" in result.stdout

    state = _approved((40, 4))
    _undeployed(state, 20)
    state["git"]["pr_files"] = {"sha40": ["ledger/models.py", name]}
    result, _ = _run(tmp_path / "pr", state)
    assert result.returncode == 0, result.stderr
    assert _merged(result) == []
    assert "PR #40 adds a migration" in result.stdout


def test_cancelled_deploy_does_not_hide_a_broken_staging(tmp_path: Path) -> None:
    state = _approved((40, 4), issues=[_issue(6, "ready", "bug", "deploy-failure")])
    _broken(state)
    cancelled = {"status": "completed", "conclusion": "cancelled", "headSha": "u", "databaseId": 3}
    state["runs"]["deploy-staging.yml"].insert(0, cancelled)
    result, _ = _run(tmp_path, state)
    assert result.returncode == 0, result.stderr
    assert _merged(result) == []
    assert "staging is broken" in result.stdout


def test_unknown_deploy_sha_fails_closed(tmp_path: Path) -> None:
    # The last good deploy isn't in the checkout's history, so the queue can't be counted.
    state = _approved((40, 4))
    state["git"] = {"missing": ["s"]}
    result, _ = _run(tmp_path, state)
    assert result.returncode == 0, result.stderr
    assert _merged(result) == []


def test_migration_waits_for_empty_queue(tmp_path: Path) -> None:
    # The migration has to deploy on its own, so it waits; the next PR in line doesn't.
    state = _approved((40, 4), (41, 5))
    _undeployed(state, 20)
    state["git"]["pr_files"] = {"sha40": ["ledger/models.py", "ledger/migrations/0002_rules.py"]}
    result, _ = _run(tmp_path, state)
    assert result.returncode == 0, result.stderr
    assert _merged(result) == ["41"]
    assert "PR #40 adds a migration" in result.stdout

    state = _approved((40, 4), (41, 5))
    state["git"] = {"pr_files": {"sha40": ["ledger/migrations/0002_rules.py"]}}
    result, _ = _run(tmp_path / "b", state)
    assert result.returncode == 0, result.stderr
    assert _merged(result) == ["40"]


def test_behind_pr_gets_rebase_not_merge(tmp_path: Path) -> None:
    state = _approved((40, 4), (41, 5))
    result, _ = _run(tmp_path, state, FAKE_BEHIND="sha40")
    assert result.returncode == 0, result.stderr
    assert _merged(result) == []
    assert _rebase(40) in _acts(result)
    assert _rebase(41) not in _acts(result)


def test_no_rebase_dispatch_while_one_is_in_flight(tmp_path: Path) -> None:
    # A rebase that's queued or running for the PR will hand back when it ends. Asking
    # again would only queue a second one behind it. Another PR's run doesn't count.
    state = _approved((40, 4))
    state["runs"]["rebase.yml"] = [
        {"status": "completed", "displayTitle": "Rebase #40"},
        {"status": "in_progress", "displayTitle": "Rebase #41"},
    ]
    result, _ = _run(tmp_path / "a", state, FAKE_BEHIND="sha40")
    assert result.returncode == 0, result.stderr
    assert _rebase(40) in _acts(result)

    for status in ("queued", "in_progress", "waiting"):
        state["runs"]["rebase.yml"] = [{"status": status, "displayTitle": "Rebase #40"}]
        result, _ = _run(tmp_path / status, state, FAKE_BEHIND="sha40")
        assert result.returncode == 0, result.stderr
        assert _merged(result) == []
        assert _rebase(40) not in _acts(result)
        assert "its rebase is already running" in result.stdout


def test_failed_clean_rebase_dispatches_agent_rebase(tmp_path: Path) -> None:
    # The trusted job couldn't rebase this head (a conflict, workflow files or an error),
    # so the agent's rebase run takes it, under the same rebase-N cap.
    for clean in ("failure", "error"):
        state = _approved((40, 4))
        state["statuses"]["sha40"].insert(0, {"context": "rebase-clean", "state": clean})
        result, _ = _run(tmp_path / clean, state, FAKE_BEHIND="sha40")
        assert result.returncode == 0, result.stderr
        acts = _acts(result)
        assert _merged(result) == []
        assert _rebase(40) not in acts
        assert _started(result) == ["rebase #40"]
        assert "gh pr edit 40 -R o/r --add-label rebase-1" in acts

    # After two agent rebases in a row, Eddie.
    state = _approved((40, 4))
    state["prs"][0]["labels"] += _labels("rebase-1", "rebase-2")
    state["statuses"]["sha40"].insert(0, {"context": "rebase-clean", "state": "failure"})
    result, _ = _run(tmp_path / "capped", state, FAKE_BEHIND="sha40")
    assert result.returncode == 10, result.stderr  # asking Eddie changed the state
    assert _started(result) == []
    assert "gh pr edit 40 -R o/r --add-label needs-human" in _acts(result)

    # A clean rebase that went fine leaves no failure, so the trusted job is asked again.
    state = _approved((40, 4))
    state["statuses"]["sha40"].insert(0, {"context": "rebase-clean", "state": "success"})
    result, _ = _run(tmp_path / "ok", state, FAKE_BEHIND="sha40")
    assert result.returncode == 0, result.stderr
    assert _rebase(40) in _acts(result)
    assert _started(result) == []


def test_unread_feedback_stops_the_merge(tmp_path: Path) -> None:
    state = _approved((40, 4))
    feedback = json.dumps([{"at": "2026-11-29T10:00:00Z", "url": "u", "where": "", "body": "x"}])
    result, _ = _run(tmp_path, state, FAKE_FEEDBACK=feedback)
    assert result.returncode == 10, result.stderr
    assert _merged(result) == []
    assert "gh pr edit 40 -R o/r --add-label eddie --add-label eddie-new" in _acts(result)


def _broken(state: dict[str, Any]) -> None:
    failed = {"status": "completed", "conclusion": "failure", "headSha": "t", "databaseId": 2}
    state["runs"]["deploy-staging.yml"].insert(0, failed)


def test_no_merge_while_staging_is_broken(tmp_path: Path) -> None:
    state = _approved((40, 4), issues=[_issue(6, "ready", "bug", "deploy-failure")])
    _broken(state)
    result, _ = _run(tmp_path, state)
    assert result.returncode == 0, result.stderr
    assert _merged(result) == []
    assert "staging is broken" in result.stdout


def test_deploy_fix_merges_while_staging_is_broken(tmp_path: Path) -> None:
    # Only the fix can unbreak staging, so the deploy queue and its migration don't hold it.
    issues = [_issue(6, "ready", "bug", "deploy-failure")]
    state = _approved((40, 4), (41, 6), issues=issues)
    _broken(state)
    _undeployed(state, *range(20, 30))
    state["git"]["pr_files"] = {"sha41": ["ledger/migrations/0003_fix.py"]}
    result, _ = _run(tmp_path, state)
    assert result.returncode == 0, result.stderr
    assert _merged(result) == ["41"]


def test_no_merge_while_deploy_fix_verifies(tmp_path: Path) -> None:
    issues = [_issue(6, "verifying", "bug", "deploy-failure")]
    state = _approved((40, 4), issues=issues)
    result, _ = _run(tmp_path, state)
    assert result.returncode == 0, result.stderr
    assert _merged(result) == []


def _recent(state: dict[str, Any], pr: int) -> None:
    """The PR changed half an hour ago, so no gate has held it for an hour yet."""
    at = datetime.fromtimestamp(datetime.now(UTC).timestamp() - 1800, UTC)
    for p in state["prs"]:
        if p["number"] == pr:
            p["updatedAt"] = at.strftime("%Y-%m-%dT%H:%M:%SZ")


def test_pipeline_fix_merges_while_staging_is_broken(tmp_path: Path) -> None:
    # The deploy fix hit the build cap, so it waits on the agent-build pipeline bug #7. Only
    # #7's fix can release it, and staging stays broken until then: the fix has to merge.
    issues = [
        _issue(6, "ready", "bug", "deploy-failure", "blocked-by-pipeline"),
        _issue(7, "ready", "bug", "pipeline"),
    ]
    state = _approved((40, 4), (41, 7), issues=issues)
    _broken(state)
    result, _ = _run(tmp_path, state)
    assert result.returncode == 0, result.stderr
    assert _merged(result) == ["41"]


def test_pipeline_fix_merges_while_a_deploy_fix_verifies(tmp_path: Path) -> None:
    # Verify runs broke while the deploy fix #6 was in verification, so #6 waits on the
    # agent-verify bug #7, still labelled verifying. #7's fix merges, or nothing moves again.
    issues = [
        _issue(6, "verifying", "bug", "deploy-failure", "blocked-by-pipeline"),
        _issue(7, "ready", "bug", "pipeline"),
    ]
    state = _approved((41, 7), issues=issues)
    result, _ = _run(tmp_path, state)
    assert result.returncode == 0, result.stderr
    assert _merged(result) == ["41"]

    # A pipeline fix also merges while the deploy fix is verifying normally.
    issues[0]["labels"] = _labels("verifying", "bug", "deploy-failure")
    result, _ = _run(tmp_path / "b", state)
    assert result.returncode == 0, result.stderr
    assert _merged(result) == ["41"]


def test_a_parked_deploy_fix_in_verification_holds_no_merge(tmp_path: Path) -> None:
    # The deploy fix waits on a pipeline bug, so its verification isn't under way.
    issues = [_issue(6, "verifying", "bug", "deploy-failure", "blocked-by-pipeline")]
    state = _approved((40, 4), issues=issues)
    result, _ = _run(tmp_path, state)
    assert result.returncode == 0, result.stderr
    assert _merged(result) == ["40"]


def test_pipeline_fix_still_waits_for_a_full_deploy_queue(tmp_path: Path) -> None:
    state = _approved((41, 7), issues=[_issue(7, "ready", "bug", "pipeline")])
    _undeployed(state, *range(20, 30))
    result, _ = _run(tmp_path, state)
    assert result.returncode == 0, result.stderr
    assert _merged(result) == []


GATE_NOTE = "gh pr comment 40 -R o/r --body-file <<< @eduardanghel PR #40 is approved and green"


def test_eddie_hears_of_a_pr_held_by_a_gate_for_an_hour(tmp_path: Path) -> None:
    # Held for over an hour (its updatedAt is long ago): Eddie is told once, and the PR
    # isn't parked, so it merges by itself when the gate opens.
    state = _approved((40, 4), issues=[_issue(6, "ready", "bug", "deploy-failure")])
    _broken(state)
    result, calls = _run(tmp_path, state)
    assert result.returncode == 0, result.stderr
    notes = [a for a in _acts(result) if a.startswith(GATE_NOTE)]
    assert len(notes) == 1, _acts(result)
    assert "staging is broken" in notes[0]
    assert "gh pr edit 40 -R o/r --add-label gate-held" in _acts(result)
    assert not [a for a in _acts(result) if "needs-human" in a]
    # The snapshot's labels say whether he was told, so no comments are read.
    assert not [c for c in calls if "issues/40/comments" in c]

    # Told already: not again, and still nothing read.
    state["prs"][0]["labels"].append({"name": "gate-held"})
    result, calls = _run(tmp_path / "b", state)
    assert result.returncode == 0, result.stderr
    assert not [a for a in _acts(result) if a.startswith(GATE_NOTE)]
    assert not [c for c in calls if "issues/40/comments" in c]

    # Held half an hour: nothing to say yet.
    state["prs"][0]["labels"].pop()
    _recent(state, 40)
    result, _ = _run(tmp_path / "c", state)
    assert result.returncode == 0, result.stderr
    assert "PR #40 waits: staging is broken" in result.stdout
    assert not [a for a in _acts(result) if a.startswith(GATE_NOTE)]


def test_eddie_hears_of_a_pr_held_by_a_verifying_deploy_fix(tmp_path: Path) -> None:
    state = _approved((40, 4), issues=[_issue(6, "verifying", "bug", "deploy-failure")])
    result, _ = _run(tmp_path, state)
    assert result.returncode == 0, result.stderr
    notes = [a for a in _acts(result) if a.startswith(GATE_NOTE)]
    assert len(notes) == 1 and "verification" in notes[0], _acts(result)


def test_rebase_goes_out_while_a_deploy_runs(tmp_path: Path) -> None:
    # Only the merge waits for the deploy. The rebase and its CI can run meanwhile.
    state = _approved((40, 4))
    _deploy_running(state)
    result, _ = _run(tmp_path, state, FAKE_BEHIND="sha40")
    assert result.returncode == 0, result.stderr
    assert _rebase(40) in _acts(result)
    assert _merged(result) == []

    result, _ = _run(tmp_path / "b", state)
    assert result.returncode == 0, result.stderr
    assert _merged(result) == []
    assert "nothing merges until it ends" in result.stdout


# --- deploys: verify what's deployed, and a failed deploy's batch --------------------------


def _verifying(n: int, pr: int, *labels: str, merge: str | None = None) -> dict[str, Any]:
    """An issue waiting for verification, and its merged PR (merge commit m<pr> by default)."""
    state = _state([_issue(n, "verifying", *labels)])
    merged = _pr(pr, n, "agent-pr", state="MERGED")
    state["prs"].append({**merged, "mergeCommit": merge or f"m{pr}"})
    return state


def _deploy_running(state: dict[str, Any], status: str = "in_progress") -> None:
    run = {"status": status, "conclusion": "", "headSha": "u", "databaseId": 9}
    state["runs"]["deploy-staging.yml"].insert(0, run)


def test_verify_waits_until_deployed(tmp_path: Path) -> None:
    # The last good deploy doesn't contain the merge yet, so there's nothing to verify.
    state = _verifying(7, 30)
    result, calls = _run(tmp_path / "a", state)
    assert result.returncode == 0, result.stderr
    assert _started(result) == []
    assert "git merge-base --is-ancestor m30 s" in calls
    assert "#7: its merge isn't deployed yet" in result.stdout

    state["git"] = {"deployed": ["m30"]}
    result, _ = _run(tmp_path / "b", state)
    assert result.returncode == 0, result.stderr
    assert _started(result) == ["verify #7"]

    # A merged PR whose merge commit the snapshot doesn't have: it can't tell, so it waits.
    state = _verifying(7, 30)
    state["prs"][0]["mergeCommit"] = None
    state["git"] = {"deployed": ["m30"]}
    result, _ = _run(tmp_path / "c", state)
    assert result.returncode == 0, result.stderr
    assert _started(result) == []

    # Nor when the last good deploy isn't known.
    state = _verifying(7, 30)
    state["git"] = {"deployed": ["m30"]}
    state["runs"]["deploy-staging.yml"] = []
    result, _ = _run(tmp_path / "d", state)
    assert result.returncode == 0, result.stderr
    assert _started(result) == []


def test_verify_waits_while_deploy_running(tmp_path: Path) -> None:
    for status in ("in_progress", "queued"):
        state = _verifying(7, 30)
        state["git"] = {"deployed": ["m30"]}
        _deploy_running(state, status)
        result, _ = _run(tmp_path / status, state)
        assert result.returncode == 0, result.stderr
        assert _started(result) == []
        assert "verifies wait for it" in result.stdout


def test_work_goes_on_while_a_deploy_runs(tmp_path: Path) -> None:
    # A deploy no longer stops the pass: builds and PR steps start, but nothing merges.
    state = _approved((40, 4), (41, 5), issues=[_issue(1, "ready", "kind:chunk")])
    state["statuses"].pop("sha41")
    _deploy_running(state)
    result, _ = _run(tmp_path, state)
    assert result.returncode == 0, result.stderr
    assert _merged(result) == []
    assert DEPLOY not in _acts(result)
    assert _started(result) == ["review #41", "build #1"]


def _bug_body(result: subprocess.CompletedProcess[str]) -> str:
    """The deploy-failure bug the pass filed, with its multi-line body."""
    assert len([a for a in _acts(result) if a.startswith("gh issue create")]) == 1, result.stdout
    return result.stdout.split("→ gh issue create", 1)[1]


def test_deploy_failure_lists_batch(tmp_path: Path) -> None:
    state = _state([])
    _broken(state)
    state["git"] = {"merges": ["PR 20 (#20)", "Merge pull request #21 from o/eddie/tweak"]}
    # An agent wrote this title: it must not ping anyone or hide the rest of the body.
    state["git"]["merges"].append("Ping @someone <!-- `x` (#22)")
    result, calls = _run(tmp_path / "a", state)
    assert result.returncode == 10, result.stderr
    body = _bug_body(result)
    assert "--label deploy-failure" in body
    assert "git log --merges --first-parent --format=%s s..t" in calls
    assert "- `PR 20 (#20)`: https://github.com/o/r/pull/20/files" in body
    hand = "- `Merge pull request #21 from o/eddie/tweak`: https://github.com/o/r/pull/21/files"
    assert hand in body
    assert "- `Ping @someone <!-- 'x' (#22)`: https://github.com/o/r/pull/22/files" in body

    # No successful deploy on record: every merge is a suspect, and the run says more.
    state = _state([])
    failed = {"status": "completed", "conclusion": "failure", "headSha": "t", "databaseId": 2}
    state["runs"]["deploy-staging.yml"] = [{**failed, "url": "U"}]
    result, _ = _run(tmp_path / "b", state)
    assert result.returncode == 10, result.stderr
    body = _bug_body(result)
    assert "every merge since the last known good deploy (unknown)" in body
    assert "The failed run is U." in body

    # A deploy cancelled after the failure leaves it broken, and the bug is about the failure.
    state = _state([])
    _broken(state)
    cancelled = {"status": "completed", "conclusion": "cancelled", "headSha": "u", "databaseId": 3}
    state["runs"]["deploy-staging.yml"].insert(0, cancelled)
    result, _ = _run(tmp_path / "c", state)
    assert result.returncode == 10, result.stderr
    assert "--title Staging deploy failed at t" in _bug_body(result)

    # While a newer deploy runs, it may yet go green, so no bug is filed.
    state = _state([])
    _broken(state)
    _deploy_running(state, "queued")
    result, _ = _run(tmp_path / "d", state)
    assert result.returncode == 0, result.stderr
    assert not any(a.startswith("gh issue create") for a in _acts(result))


def test_deploy_failure_bug_gets_its_body_as_a_file(tmp_path: Path) -> None:
    # The failed step's log is untrusted and can be long, so it reaches gh in a file, never
    # on the command line, and arrives exactly as it was.
    state = _state([])
    _broken(state)
    line = "Error: $(touch pwned) `id` \"quoted\" 'single' ${HOME} \\n"
    state["failed_log"] = line + "\n"
    result, calls = _run(tmp_path, state, DRY_RUN="false")
    assert result.returncode == 10, result.stderr
    (create,) = [c for c in calls if c.startswith("issue create")]
    assert " --body " not in create
    assert "--label deploy-failure" in create
    assert "--body-file <<< The staging deploy of t failed" in create
    assert line in create
    assert not (tmp_path / "pwned").exists()


def test_parked_pipeline_fix_gets_its_comment_as_a_file(tmp_path: Path) -> None:
    # PR #21 fixes pipeline bug #3 and its review has used every try. dispatch_capped
    # parks it with a comment to Eddie on the PR, which reaches gh whole, in a file.
    green = _green_prs((21, 3), labels=TRIES)
    state = _state([_issue(3, "pipeline", "bug")], prs=green["prs"])
    state["runs"]["ci.yml"] = green["ci"]
    result, calls = _run(tmp_path, state, DRY_RUN="false")
    assert result.returncode == 10, result.stderr
    comments = [c for c in calls if c.startswith(("pr comment", "issue comment"))]
    assert comments == [
        "pr comment 21 -R o/r --body-file <<< @eduardanghel The review agent failed 3 times"
        " in a row without a result on this pipeline fix, so it's parked. The run logs are"
        " in the Actions tab. Reply here to retry."
    ]
    assert "pr edit 21 -R o/r --add-label needs-human" in calls
    assert not any(c.startswith("workflow run agent.yml") for c in calls)


@pytest.mark.parametrize("case", ["quiet", "parked", "deploy-failure"])
def test_temp_files_go_when_the_pass_ends(tmp_path: Path, case: str) -> None:
    # Every temp file the pass makes lives in $BODIES, which its EXIT trap removes.
    if case == "quiet":
        state = _state([])
    elif case == "parked":
        green = _green_prs((21, 3), labels=TRIES)
        state = _state([_issue(3, "pipeline", "bug")], prs=green["prs"])
        state["runs"]["ci.yml"] = green["ci"]
    else:
        state = _state([])
        _broken(state)
        state["failed_log"] = "Error: boom\n"
    tmpdir = tmp_path / "tmpdir"
    tmpdir.mkdir()
    result, _ = _run(tmp_path / "run", state, DRY_RUN="false", TMPDIR=str(tmpdir))
    assert result.returncode in (0, 10), result.stderr
    assert list(tmpdir.iterdir()) == []


def test_no_gh_call_takes_a_body_on_its_command_line() -> None:
    # Every body goes through act_body and gh_body, so none can hit the 128 KiB cap on one
    # argument or carry untrusted text on the command line.
    text = (SCRIPTS / "orchestrate.sh").read_text()
    assert not re.findall(r"--body[ =]", text)


def test_newer_green_deploy_clears_broken(tmp_path: Path) -> None:
    # The deploy fix merged and a newer deploy went green: no new bug, and the fix is verified.
    state = _verifying(6, 41, "bug", "deploy-failure")
    green = {"status": "completed", "conclusion": "success", "headSha": "v", "databaseId": 4}
    _broken(state)
    state["runs"]["deploy-staging.yml"].insert(0, green)
    state["git"] = {"deployed": ["m41"]}
    result, calls = _run(tmp_path / "a", state)
    assert result.returncode == 0, result.stderr
    assert "git merge-base --is-ancestor m41 v" in calls
    acts = _acts(result)
    assert not any(a.startswith("gh issue create") or "--remove-label verifying" in a for a in acts)
    assert _started(result) == ["verify #6"]

    # Once the fix is verified and closed, merges go on.
    state = _approved((40, 4))
    _broken(state)
    state["runs"]["deploy-staging.yml"].insert(0, green)
    result, _ = _run(tmp_path / "b", state)
    assert result.returncode == 0, result.stderr
    assert _merged(result) == ["40"]


def test_only_deploy_fix_merges_when_broken(tmp_path: Path) -> None:
    issues = [_issue(6, "ready", "bug", "deploy-failure")]
    state = _approved((40, 4), (41, 6), issues=issues)
    _broken(state)
    result, _ = _run(tmp_path / "a", state)
    assert result.returncode == 0, result.stderr
    assert _merged(result) == ["41"]
    assert "staging is broken" in result.stdout

    # Not even the fix merges while a deploy runs: what staging is about to be isn't known.
    _deploy_running(state)
    result, _ = _run(tmp_path / "b", state)
    assert result.returncode == 0, result.stderr
    assert _merged(result) == []
    assert "a staging deploy is in flight; nothing merges until it ends" in result.stdout

    # While the fix waits for verification, nothing else merges.
    issues = [_issue(6, "verifying", "bug", "deploy-failure")]
    state = _approved((40, 4), issues=issues)
    result, _ = _run(tmp_path / "c", state)
    assert result.returncode == 0, result.stderr
    assert _merged(result) == []


def test_deploy_fix_sent_back_twice_is_not_a_pipeline_failure(tmp_path: Path) -> None:
    # Its builds opened PRs that merged, and each deploy failed again. Each time it goes
    # back to a build with its attempts given back, so a third build is a build like any
    # other, not "ended without a result 3 times".
    state = _state([_issue(6, "verifying", "bug", "deploy-failure", "attempt-1", "attempt-2")])
    _broken(state)
    result, _ = _run(tmp_path, state)
    assert result.returncode == 10, result.stderr
    back = [
        a for a in _acts(result) if a.startswith("gh issue edit 6") and "--add-label ready" in a
    ]
    assert back, _acts(result)
    assert "--remove-label attempt-1" in back[0] and "--remove-label attempt-2" in back[0]

    state["issues"] = [_issue(6, "ready", "bug", "deploy-failure")]
    state["prs"] = [_pr(30, 6, "agent-pr", state="MERGED")]
    state["comments"] = {"6": ["Merged in #30. It will be verified on staging after the deploy."]}
    result, _ = _run(tmp_path / "b", state, FAKE_BUG_ARGS=str(tmp_path / "bugs"))
    assert result.returncode == 0, result.stderr
    assert _started(result) == ["build #6"]
    assert "--step" not in (tmp_path / "bugs").read_text()  # no pipeline bug filed


def test_verify_waits_while_staging_is_broken(tmp_path: Path) -> None:
    # The merge is in the last good deploy, but a newer one failed: staging isn't that code.
    state = _verifying(7, 30)
    state["git"] = {"deployed": ["m30"]}
    _broken(state)
    state["issues"].append(_issue(6, "bug", "deploy-failure"))  # filed already
    result, _ = _run(tmp_path, state)
    assert result.returncode == 0, result.stderr
    assert _started(result) == []


def test_timed_out_deploy_is_broken(tmp_path: Path) -> None:
    # Any ending but success breaks staging, or nothing would file a bug and nothing merge.
    state = _approved((40, 4))
    timed_out = {"status": "completed", "conclusion": "timed_out", "headSha": "t", "databaseId": 2}
    state["runs"]["deploy-staging.yml"].insert(0, timed_out)
    result, _ = _run(tmp_path / "a", state)
    assert result.returncode == 10, result.stderr
    assert _merged(result) == []
    assert "staging is broken" in result.stdout
    assert "--title Staging deploy failed at t" in _bug_body(result)

    # A skipped deploy after it doesn't hide it.
    skipped = {"status": "completed", "conclusion": "skipped", "headSha": "u", "databaseId": 3}
    state["runs"]["deploy-staging.yml"].insert(0, skipped)
    result, _ = _run(tmp_path / "b", state)
    assert result.returncode == 10, result.stderr
    assert _merged(result) == []
    assert "--title Staging deploy failed at t" in _bug_body(result)


def test_ancestry_error_is_logged(tmp_path: Path) -> None:
    state = _verifying(7, 30)
    state["git"] = {"ancestry_error": True}
    result, _ = _run(tmp_path, state)
    assert result.returncode == 0, result.stderr
    assert _started(result) == []
    assert "fatal: Not a valid commit name m30" in result.stdout


def test_skipped_deploy_does_not_redeploy_forever(tmp_path: Path) -> None:
    # deploy-staging.yml skips itself when staging isn't configured, and still wakes us.
    # Redeploying on a skip would loop: only a cancelled deploy is redeployed.
    state = _state([_issue(6, "verifying", "bug", "deploy-failure")])
    _broken(state)
    skipped = {"status": "completed", "conclusion": "skipped", "headSha": "u", "databaseId": 3}
    state["runs"]["deploy-staging.yml"].insert(0, skipped)
    result, _ = _run(tmp_path, state)
    assert DEPLOY not in _acts(result), result.stdout


# --- wake-ups instead of polling ----------------------------------------------------------


def test_ci_running_exits_zero_not_poll(tmp_path: Path) -> None:
    # CI on a branch wakes the orchestrator when it finishes (ci.yml's wake job), so a pass
    # that only waits on CI ends instead of polling the shared API budget away.
    state = _state([], prs=[_pr(20, 1, "agent-pr")])
    running = {**_green("sha20"), "status": "in_progress", "conclusion": None}
    running["startedAt"] = _now_iso()
    state["runs"]["ci.yml"] = [running]
    result, _ = _run(tmp_path, state)
    assert result.returncode == 0, result.stderr
    assert "PR #20: CI running" in result.stdout

    # Starting CI, or re-running a cancelled one, gets the same wake-up.
    state["runs"]["ci.yml"] = []
    result, _ = _run(tmp_path / "b", state)
    assert result.returncode == 0, result.stderr
    assert "gh workflow run ci.yml -R o/r --ref claude/issue-1" in _acts(result)
    state["runs"]["ci.yml"] = [{**_green("sha20"), "conclusion": "cancelled"}]
    result, _ = _run(tmp_path / "c", state)
    assert result.returncode == 0, result.stderr
    assert "gh run rerun 70 -R o/r" in _acts(result)


def test_run_in_hand_back_not_counted(tmp_path: Path) -> None:
    # #1's build has published (pushed and reported) and is only handing back. Its PR can
    # take its next step, but the run still counts towards the cap until it completes.
    green = _green_prs((20, 1))
    state = _state([_issue(1, "kind:chunk")], prs=green["prs"])
    state["runs"]["ci.yml"] = green["ci"]
    _in_flight(state, ("build", 1))
    state["run_jobs"] = {
        "900": [
            {"databaseId": 1, "name": "work", "status": "completed", "conclusion": "success"},
            {"databaseId": 2, "name": "publish", "status": "completed", "conclusion": "success"},
            {"databaseId": 3, "name": "hand-back", "status": "in_progress", "conclusion": None},
        ]
    }
    # Two runs at most for ordinary work: the review is the second.
    result, _ = _run(tmp_path, state, MAX_RUNS="4")
    assert result.returncode == 0, result.stderr
    assert _started(result) == ["review #20"]
    assert "2 in flight" in result.stdout

    # With room for one, the run in hand-back still fills it.
    result, _ = _run(tmp_path / "b", state, MAX_RUNS="3")
    assert result.returncode == 0, result.stderr
    assert _started(result) == []

    # Still publishing: it may push a new head, so the PR waits for it.
    state["run_jobs"]["900"][1]["status"] = "in_progress"
    result, _ = _run(tmp_path / "c", state, MAX_RUNS="4")
    assert result.returncode == 0, result.stderr
    assert _started(result) == []
    assert "PR #20 has an agent run in flight" in result.stdout


def test_item_whose_run_has_published_is_not_fresh(tmp_path: Path) -> None:
    # #1's build opened PR #20 a moment ago and is handing back. Its run is listed, so the
    # PR's fresh change is that run's, not a run that may be starting: no poll for it.
    green = _green_prs((20, 1))
    green["prs"][0]["updatedAt"] = _now_iso()
    state = _state([_issue(1, "kind:chunk")], prs=green["prs"])
    state["runs"]["ci.yml"] = green["ci"]
    _in_flight(state, ("build", 1), ("review", 21))
    state["run_jobs"] = {
        str(900 + i): [{"databaseId": 1, "name": "publish", "status": "completed"}] for i in (0, 1)
    }
    state["issues"][0]["updatedAt"] = _now_iso()
    # The run last changed after the PR did: its publish made that change.
    for run in state["runs"]["agent.yml"]:
        run["updatedAt"] = _now_iso(5)
    result, _ = _run(tmp_path, state)
    assert result.returncode == 0, result.stdout
    assert "changed in the last 2 minutes" not in result.stdout
    assert _started(result) == ["review #20"]

    # The PR changed after the run's publish finished, so a newer run may be starting for
    # it (one an earlier pass dispatched, not listed yet): wait it out.
    for run in state["runs"]["agent.yml"]:
        run["updatedAt"] = _now_iso(-60)
    result, _ = _run(tmp_path / "b", state)
    assert result.returncode == 11, result.stdout
    assert _started(result) == []


def test_reported_held_pr_is_not_fresh(tmp_path: Path) -> None:
    # The pipeline's own note to Eddie touched it. An approved PR a gate holds has no run
    # an earlier pass could have started, so there's nothing to wait for.
    pr = _pr(40, 4, "agent-pr", "gate-held")
    pr["updatedAt"] = _now_iso()
    state = _state([_issue(6, "ready", "bug", "deploy-failure")], prs=[pr])
    state["runs"]["ci.yml"] = [_green("sha40")]
    state["statuses"] = {"sha40": [{"context": "agent-review", "state": "success"}]}
    failed = {"status": "completed", "conclusion": "failure", "headSha": "t", "databaseId": 2}
    state["runs"]["deploy-staging.yml"].insert(0, failed)
    result, _ = _run(tmp_path, state)
    assert "PR #40 changed in the last 2 minutes" not in result.stdout, result.stdout

    # Eddie commented since (eddie-new): a fix run may be starting, so it's fresh again.
    pr["labels"].append({"name": "eddie-new"})
    result, _ = _run(tmp_path / "b", state)
    assert "PR #40 changed in the last 2 minutes" in result.stdout, result.stdout


def test_parked_pr_is_not_fresh(tmp_path: Path) -> None:
    # Asking Eddie touched the PR a moment ago. A parked PR starts nothing, so there's no
    # run to wait for.
    for label in ("needs-human", "held", "hold", "blocked-by-pipeline"):
        pr = _pr(20, 1, "agent-pr", label)
        pr["updatedAt"] = _now_iso()
        result, _ = _run(tmp_path / label, _state([], prs=[pr]))
        assert result.returncode == 0, (label, result.stdout)


def test_stuck_ci_asks_eddie(tmp_path: Path) -> None:
    # CI that has run for over an hour won't wake anyone soon, so Eddie is asked.
    state = _state([], prs=[_pr(20, 1, "agent-pr")])
    stuck = {**_green("sha20"), "status": "in_progress", "conclusion": None}
    stuck["startedAt"] = _now_iso(-7200)
    state["runs"]["ci.yml"] = [stuck]
    result, _ = _run(tmp_path, state)
    assert result.returncode == 10, result.stderr
    assert "gh pr edit 20 -R o/r --add-label needs-human" in _acts(result)
    assert any("running for over an hour" in a for a in _acts(result))


def test_fresh_item_says_how_long_to_wait(tmp_path: Path) -> None:
    # The loop can't poll a fresh item away in a few quick passes, so the pass says when
    # the youngest fresh item stops being fresh.
    old = _issue(7, "verifying", "try-1")
    old["updatedAt"] = _now_iso(-90)
    young = _issue(8, "verifying", "try-1")
    young["updatedAt"] = _now_iso(-30)
    wait = tmp_path / "fresh-wait"
    result, _ = _run(tmp_path / "a", _state([old, young]), FRESH_WAIT_FILE=str(wait))
    assert result.returncode == 11, result.stderr
    assert 80 <= int(wait.read_text()) <= 91

    # Waiting only on mergeability writes nothing.
    pr = _pr(20, 1, "agent-pr")
    pr["mergeable"] = "UNKNOWN"
    state = _state([], prs=[pr])
    state["runs"]["ci.yml"] = [_green("sha20")]
    state["statuses"] = {"sha20": [{"context": "agent-review", "state": "success"}]}
    wait.write_text("")
    result, _ = _run(tmp_path / "b", state, FRESH_WAIT_FILE=str(wait))
    assert result.returncode == 11, result.stderr
    assert wait.read_text() == ""


# --- start-list item 8: follow-up triage ---------------------------------------------------

TRACKER_BODY = (
    "Non-blocking follow-ups.\n\n- [x] Done already (from #1)\n- [ ] Cache FX (from #2)\n"
)
TRIAGE = "gh workflow run agent.yml -R o/r --ref staging -f mode=triage -f number=88"
# MAX_RUNS 3 leaves one ordinary run slot, so a single startable follow-up fills the backlog.
BACKLOG_OF_ONE = {"MAX_RUNS": "3"}


def _tracker(body: str = TRACKER_BODY, *labels: str, title: str = "Follow-ups") -> dict[str, Any]:
    return {**_issue(88, "tracker", *labels, title=title), "body": body, "milestone": None}


def test_triage_starts_when_the_tracker_has_unticked_items(tmp_path: Path) -> None:
    result, _ = _run(tmp_path, _state([_tracker()]))
    assert result.returncode == 0, result.stderr
    assert TRIAGE in _acts(result)
    assert "gh issue edit 88 -R o/r --add-label try-1" in _acts(result)


def test_no_triage_when_every_item_is_ticked(tmp_path: Path) -> None:
    result, _ = _run(tmp_path, _state([_tracker("- [x] Done (from #1)\n")]))
    assert result.returncode == 0, result.stderr
    assert TRIAGE not in _acts(result)


def test_triage_finds_the_tracker_by_title_and_label(tmp_path: Path) -> None:
    old = _tracker(title="Follow-ups: M2 Enable Banking + ledger")
    unlabelled = {**_issue(88, title="Follow-ups"), "body": TRACKER_BODY}
    for issues in ([old], [unlabelled]):
        result, _ = _run(tmp_path / str(len(issues[0]["labels"])), _state(issues))
        assert result.returncode == 0, result.stderr
        assert not any("mode=triage" in a for a in _acts(result))


def test_no_triage_while_a_follow_up_issue_is_ready_or_building(tmp_path: Path) -> None:
    for i, labels in enumerate((("ready",), ("ready", "in-progress"))):
        issue = {**_issue(50, "follow-up", "kind:chunk", *labels), "milestone": None}
        result, _ = _run(tmp_path / str(i), _state([_tracker(), issue]), **BACKLOG_OF_ONE)
        assert result.returncode == 0, result.stderr
        assert TRIAGE not in _acts(result)
        assert "follow-up issues are still waiting to be built" in result.stdout


def test_triage_starts_while_a_follow_up_issue_is_verified(tmp_path: Path) -> None:
    issue = {**_issue(50, "follow-up", "kind:chunk", "verifying"), "milestone": None}
    result, _ = _run(tmp_path, _state([_tracker(), issue]))
    assert result.returncode == 0, result.stderr
    assert TRIAGE in _acts(result)


def test_no_triage_while_a_triage_run_is_in_flight(tmp_path: Path) -> None:
    state = _state([_tracker()])
    _in_flight(state, ("triage", 88))
    result, _ = _run(tmp_path, state)
    assert result.returncode == 0, result.stderr
    assert TRIAGE not in _acts(result)


def test_no_triage_while_a_plan_run_is_in_flight(tmp_path: Path) -> None:
    state = _state([_tracker(), _issue(30, "kind:plan", "in-progress")])
    _in_flight(state, ("plan", 30))
    result, _ = _run(tmp_path, state)
    assert result.returncode == 0, result.stderr
    assert TRIAGE not in _acts(result)
    assert "a plan is in flight; triage waits" in result.stdout


def test_no_triage_while_a_plan_pr_is_open(tmp_path: Path) -> None:
    state = _state(
        [_tracker(), _issue(30, "kind:plan")], prs=[_pr(31, 30, "agent-pr", "kind:plan")]
    )
    result, _ = _run(tmp_path, state)
    assert result.returncode == 0, result.stderr
    assert TRIAGE not in _acts(result)


def test_no_triage_in_the_pass_that_starts_a_plan(tmp_path: Path) -> None:
    result, _ = _run(tmp_path, _state([_tracker(), _issue(30, "ready", "kind:plan")]))
    assert result.returncode == 0, result.stderr
    assert any("mode=plan -f number=30" in a for a in _acts(result))
    assert TRIAGE not in _acts(result)
    assert "a plan started this pass" in result.stdout


def test_triage_comes_after_builds(tmp_path: Path) -> None:
    result, _ = _run(tmp_path, _state([_tracker(), _issue(1, "ready", "kind:chunk")]))
    assert result.returncode == 0, result.stderr
    runs = _builds(result)
    assert runs[-1] == TRIAGE
    assert any("mode=build -f number=1" in r for r in runs[:-1])


def test_no_triage_while_a_priority_issue_holds_the_pipeline(tmp_path: Path) -> None:
    state = _state([_tracker()])
    result, _ = _run(tmp_path, state, FAKE_HOLDING="4")
    assert result.returncode == 0, result.stderr
    assert TRIAGE not in _acts(result)


def test_no_triage_on_a_parked_tracker(tmp_path: Path) -> None:
    result, _ = _run(tmp_path, _state([_tracker(TRACKER_BODY, "needs-human")]))
    assert result.returncode == 0, result.stderr
    assert TRIAGE not in _acts(result)


def _follow_up(n: int, *labels: str) -> dict[str, Any]:
    return {**_issue(n, "follow-up", "kind:chunk", *labels), "milestone": None}


def test_no_triage_while_a_follow_up_issue_is_being_built(tmp_path: Path) -> None:
    # In progress alone, with its ready label already gone.
    state = _state([_tracker(), _follow_up(50, "in-progress")])
    result, _ = _run(tmp_path, state, **BACKLOG_OF_ONE)
    assert result.returncode == 0, result.stderr
    assert TRIAGE not in _acts(result)
    assert "follow-up issues are still waiting to be built" in result.stdout


def test_parked_follow_up_issues_dont_hold_up_triage(tmp_path: Path) -> None:
    issues = [
        _tracker(),
        _follow_up(50, "ready", "needs-human"),
        _follow_up(51, "ready", "hold"),
        _follow_up(52, "ready", "blocked-by-pipeline"),
    ]
    result, _ = _run(tmp_path, _state(issues))
    assert result.returncode == 0, result.stderr
    assert TRIAGE in _acts(result)
    assert "parked follow-up issues (#50, #51, #52) don't hold up triage" in result.stdout


def test_follow_ups_waiting_on_open_dependencies_dont_hold_up_triage(tmp_path: Path) -> None:
    # #50 waits on #60, which waits on #61: neither can start until #61 is done.
    issues = [
        _tracker(),
        {**_follow_up(50, "ready"), "body": "Depends on: #60\n"},
        {**_issue(60, "ready", "kind:chunk"), "body": "Depends on #61\n"},
        _issue(61, "kind:chunk"),
    ]
    result, _ = _run(tmp_path, _state(issues))
    assert result.returncode == 0, result.stderr
    assert TRIAGE in _acts(result)
    assert not any("mode=build -f number=50" in a for a in _acts(result))
    assert "follow-up issues waiting on open dependencies (#50) don't hold up triage" in (
        result.stdout
    )


def test_a_follow_up_whose_dependencies_are_closed_still_holds_up_triage(tmp_path: Path) -> None:
    # #60 isn't in the snapshot, so it has closed and #50 can start.
    issue = {**_follow_up(50, "ready"), "body": "Depends on: #60\n"}
    state = _state([_tracker(), issue])
    _in_flight(state, ("build", 50))  # so the pass doesn't start it and change the picture
    result, _ = _run(tmp_path, state, **BACKLOG_OF_ONE)
    assert result.returncode == 0, result.stderr
    assert TRIAGE not in _acts(result)
    assert "follow-up issues are still waiting to be built" in result.stdout


def test_a_follow_up_being_built_holds_up_triage_even_with_open_dependencies(
    tmp_path: Path,
) -> None:
    issues = [
        _tracker(),
        {**_follow_up(50, "in-progress"), "body": "Depends on: #60\n"},
        _issue(60, "kind:chunk"),
    ]
    result, _ = _run(tmp_path, _state(issues), **BACKLOG_OF_ONE)
    assert result.returncode == 0, result.stderr
    assert TRIAGE not in _acts(result)
    assert "follow-up issues are still waiting to be built" in result.stdout


def _building(*numbers: int) -> list[dict[str, Any]]:
    """Follow-ups being built whose runs have ended (their PRs are in review), so they fill
    the backlog without taking run slots."""
    return [_follow_up(n, "in-progress") for n in numbers]


def test_triage_starts_while_fewer_follow_ups_than_the_backlog_are_building(
    tmp_path: Path,
) -> None:
    # MAX_RUNS 5 leaves 3 ordinary slots, so the backlog is 3.
    result, _ = _run(tmp_path, _state([_tracker(), *_building(50, 51)]), MAX_RUNS="5")
    assert result.returncode == 0, result.stderr
    assert TRIAGE in _acts(result)


def test_no_triage_once_the_follow_up_backlog_is_full(tmp_path: Path) -> None:
    result, _ = _run(tmp_path, _state([_tracker(), *_building(50, 51, 52)]), MAX_RUNS="5")
    assert result.returncode == 0, result.stderr
    assert TRIAGE not in _acts(result)
    assert "3 follow-up issues are still waiting to be built" in result.stdout


def test_ready_follow_ups_count_toward_the_backlog(tmp_path: Path) -> None:
    # Two building and one ready to start fill a backlog of 3. The ready one is in flight so
    # the pass doesn't start it and change the picture.
    state = _state([_tracker(), *_building(50, 51), _follow_up(52, "ready")])
    _in_flight(state, ("build", 52))
    result, _ = _run(tmp_path, state, MAX_RUNS="5")
    assert result.returncode == 0, result.stderr
    assert TRIAGE not in _acts(result)
    assert "3 follow-up issues are still waiting to be built" in result.stdout


def test_parked_and_dependent_follow_ups_dont_count_toward_the_backlog(tmp_path: Path) -> None:
    issues = [
        _tracker(),
        *_building(50, 51),
        _follow_up(52, "ready", "needs-human"),
        {**_follow_up(53, "ready"), "body": "Depends on: #60\n"},
        _issue(60, "kind:chunk"),
    ]
    result, _ = _run(tmp_path, _state(issues), MAX_RUNS="5")
    assert result.returncode == 0, result.stderr
    assert TRIAGE in _acts(result)


def test_no_triage_while_a_plan_run_alone_is_in_flight(tmp_path: Path) -> None:
    state = _state([_tracker()])
    _in_flight(state, ("plan", 30))
    result, _ = _run(tmp_path, state)
    assert result.returncode == 0, result.stderr
    assert TRIAGE not in _acts(result)
    assert "a plan is in flight; triage waits" in result.stdout


def test_no_triage_while_a_plan_issue_alone_is_in_progress(tmp_path: Path) -> None:
    result, _ = _run(tmp_path, _state([_tracker(), _issue(30, "kind:plan", "in-progress")]))
    assert result.returncode == 0, result.stderr
    assert TRIAGE not in _acts(result)
    assert "a plan is in flight; triage waits" in result.stdout


def test_no_triage_while_a_deploy_fix_waits_for_verification(tmp_path: Path) -> None:
    state = _state([_tracker(), _issue(60, "deploy-failure", "bug", "verifying")])
    result, _ = _run(tmp_path, state)
    assert result.returncode == 0, result.stderr
    assert TRIAGE not in _acts(result)
    assert "triage waits for the priority issue or the deploy fix" in result.stdout


def _later(items: str, ago: int) -> str:
    """The marker apply-triage.py writes after a triage, `ago` seconds ago."""
    return f"<!-- triage-later: {items} at: {int(datetime.now(UTC).timestamp()) - ago} -->\n"


def test_no_triage_again_when_the_last_left_everything_for_later(tmp_path: Path) -> None:
    # Its own hand-back wakes the next pass. Without the marker, that pass would triage the
    # same items again, and again.
    result, _ = _run(tmp_path, _state([_tracker(TRACKER_BODY + _later("2", 3600))]))
    assert result.returncode == 0, result.stderr
    assert TRIAGE not in _acts(result)
    assert "every unticked item was left for later" in result.stdout


def test_triage_again_for_a_new_item(tmp_path: Path) -> None:
    body = TRACKER_BODY + _later("2", 3600) + "- [ ] Trim the logs (from #3)\n"
    result, _ = _run(tmp_path, _state([_tracker(body)]))
    assert result.returncode == 0, result.stderr
    assert TRIAGE in _acts(result)


def test_later_items_are_triaged_again_after_a_day(tmp_path: Path) -> None:
    result, _ = _run(tmp_path, _state([_tracker(TRACKER_BODY + _later("2", 90000))]))
    assert result.returncode == 0, result.stderr
    assert TRIAGE in _acts(result)


# A rotated tracker: the ticked lines went to an archive, and the rest keep their numbers.
ROTATED_BODY = (
    "Non-blocking follow-ups.\n\n- [ ] Cache FX (from #2) <!-- item: 63 -->\n"
    "- [ ] Page the API (from #5) <!-- item: 75 -->\n<!-- tracker-last-item: 80 -->\n"
)


def test_no_triage_again_when_stamped_items_were_all_left_for_later(tmp_path: Path) -> None:
    # Numbered by position, these would be items 1 and 2, which weren't left for later.
    body = ROTATED_BODY + _later("63,75", 3600)
    result, _ = _run(tmp_path, _state([_tracker(body)]))
    assert result.returncode == 0, result.stderr
    assert TRIAGE not in _acts(result)
    assert "every unticked item was left for later" in result.stdout


def test_triage_again_for_a_stamped_item_not_left_for_later(tmp_path: Path) -> None:
    body = ROTATED_BODY + _later("63", 3600)
    result, _ = _run(tmp_path, _state([_tracker(body)]))
    assert result.returncode == 0, result.stderr
    assert TRIAGE in _acts(result)


def test_a_line_typed_in_after_a_rotation_is_numbered_past_the_marker(tmp_path: Path) -> None:
    # By the line above, the typed line would be 76, which the last triage left for later.
    # Numbered as tracker.py does, it's 81: a new item, so triage runs.
    body = ROTATED_BODY + _later("63,75,76", 3600) + "- [ ] Typed in by hand\n"
    result, _ = _run(tmp_path, _state([_tracker(body)]))
    assert result.returncode == 0, result.stderr
    assert TRIAGE in _acts(result)


def test_a_typed_line_already_left_for_later_doesnt_triage_again(tmp_path: Path) -> None:
    body = ROTATED_BODY + _later("63,75,81", 3600) + "- [ ] Typed in by hand\n"
    result, _ = _run(tmp_path, _state([_tracker(body)]))
    assert result.returncode == 0, result.stderr
    assert TRIAGE not in _acts(result)


def test_only_the_newest_triage_marker_counts(tmp_path: Path) -> None:
    # An older marker left nothing for later; the newest left item 2.
    body = TRACKER_BODY + _later("", 7200) + _later("2", 60)
    result, _ = _run(tmp_path, _state([_tracker(body)]))
    assert result.returncode == 0, result.stderr
    assert TRIAGE not in _acts(result)


def test_fresh_triage_is_not_started_twice(tmp_path: Path) -> None:
    # The last pass started a triage (try-2) whose run isn't listed yet. Only the try-1
    # run is listed, and it completed before that label landed, so it isn't the change.
    tracker = _tracker(TRACKER_BODY, "try-1", "try-2")
    tracker["updatedAt"] = _now_iso(-20)
    state = _state([tracker])
    done = {**_listed("Agent triage #88", _now_iso(-200)), "updatedAt": _now_iso(-60)}
    state["runs"]["agent.yml"] = [done]
    result, _ = _run(tmp_path, state)
    assert result.returncode == 11, result.stderr
    assert TRIAGE not in _acts(result)


# --- prod notes in release issues --------------------------------------------------------

PROD_NOTES = """# Prod notes

Steps for the next prod deploy.

## Pending

### Add the admin's older URL (#258)

Add this line to `infra/envs/prod.tfvars`:

    admin_extra_hosts = ["admin-HASH-nw.a.run.app"]

## Done

### An older step (#100)

Already done.
"""

NO_PENDING = PROD_NOTES.replace(
    PROD_NOTES[PROD_NOTES.index("### Add") : PROD_NOTES.index("## Done")], "Nothing yet.\n\n"
)


def _notes(tmp_path: Path, text: str) -> dict[str, str]:
    path = tmp_path / "prod-notes.md"
    path.write_text(text)
    return {"PROD_NOTES": str(path)}


def _finished_milestone() -> dict[str, Any]:
    state = _state([_issue(5, "kind:chunk", state="CLOSED")])
    state["milestones"] = [{"title": "M1 Basics"}]
    return state


def _calls(result: subprocess.CompletedProcess[str], prefix: str) -> list[str]:
    # act logs a whole call, newlines and all, so each one runs to the next log entry.
    out, found, start = result.stdout, [], 0
    while (start := out.find(f"orchestrator: → {prefix}", start)) != -1:
        end = out.find("\norchestrator: ", start + 1)
        found.append(out[start : end if end != -1 else len(out)].removeprefix("orchestrator: → "))
        start += 1
    return found


def _release_body(result: subprocess.CompletedProcess[str]) -> str:
    (body,) = _calls(result, "gh issue create -R o/r --label release")
    return body


def test_release_issue_lists_pending_prod_notes(tmp_path: Path) -> None:
    result, _ = _run(tmp_path, _finished_milestone(), **_notes(tmp_path, PROD_NOTES))
    assert result.returncode == 10, result.stderr
    body = _release_body(result)
    assert "**Before you deploy**" in body
    assert "### Add the admin's older URL (#258)" in body
    assert 'admin_extra_hosts = ["admin-HASH-nw.a.run.app"]' in body
    assert "An older step" not in body  # done steps stay out
    # Before the deploy instructions, so it's read first.
    assert body.index("**Before you deploy**") < body.index("**Deploy:**")
    assert "<!-- prod-notes: " in body


def test_release_issue_without_pending_notes_has_no_section(tmp_path: Path) -> None:
    for i, env in enumerate((_notes(tmp_path, NO_PENDING), {"PROD_NOTES": str(tmp_path / "no")})):
        result, _ = _run(tmp_path / str(i), _finished_milestone(), **env)
        assert result.returncode == 10, result.stderr
        body = _release_body(result)
        assert "Before you deploy" not in body
        assert "prod-notes" not in body


FENCED_NOTES = """# Prod notes

## Pending

### Set the replica count (#300)

Add this to `infra/envs/prod.tfvars`:

```hcl
## a comment in the snippet, not a section
replicas = 2
```

~~~text
## another one, in a tilde fence
~~~

````markdown
```
## inside a longer fence, which a shorter one doesn't close
```
````

```make promote``` is inline code, not a fence.

Then run `make promote` again.

## Done

### An older step (#100)

```bash
## Pending
```

Already done.
"""


def test_a_fenced_heading_doesnt_end_a_pending_entry(tmp_path: Path) -> None:
    # A `## ` line inside a code block is part of the snippet, not the next section, so
    # the entry reaches the release issue whole. The same goes the other way: a fenced
    # `## Pending` under Done doesn't pull Done's entries in. As in CommonMark, a fence
    # closes only with a run of its own character at least as long, and a backtick line
    # with another backtick after the run is inline code, not a fence.
    result, _ = _run(tmp_path, _finished_milestone(), **_notes(tmp_path, FENCED_NOTES))
    assert result.returncode == 10, result.stderr
    body = _release_body(result)
    section = body[body.index("**Before you deploy**") : body.index("**Deploy:**")]
    assert "## a comment in the snippet, not a section\nreplicas = 2\n```" in section
    assert "## another one, in a tilde fence\n~~~" in section
    assert "## inside a longer fence, which a shorter one doesn't close\n```\n````" in section
    assert "Then run `make promote` again." in section
    assert "An older step" not in body
    assert "Already done." not in body


def test_a_fenced_entry_heading_doesnt_count_as_a_pending_entry(tmp_path: Path) -> None:
    # Pending has no entries, only a snippet whose `### ` line is code, so there's
    # nothing for Eddie to do and the release issue gets no section.
    notes = NO_PENDING.replace("Nothing yet.\n", "Nothing yet.\n\n```markdown\n### Example\n```\n")
    result, _ = _run(tmp_path, _finished_milestone(), **_notes(tmp_path, notes))
    assert result.returncode == 10, result.stderr
    body = _release_body(result)
    assert "Before you deploy" not in body
    assert "prod-notes" not in body


def test_a_backtick_line_indented_four_spaces_isnt_a_fence(tmp_path: Path) -> None:
    # Four spaces of indent make an indented code block, so this ``` is code, not a
    # fence, and the `## Done` after it still ends Pending.
    notes = PROD_NOTES.replace(
        '    admin_extra_hosts = ["admin-HASH-nw.a.run.app"]\n',
        '    ```\n    admin_extra_hosts = ["admin-HASH-nw.a.run.app"]\n',
    )
    result, _ = _run(tmp_path, _finished_milestone(), **_notes(tmp_path, notes))
    assert result.returncode == 10, result.stderr
    body = _release_body(result)
    assert "### Add the admin's older URL (#258)" in body
    assert "An older step" not in body
    assert "Already done." not in body
    assert "never closes" not in result.stdout + result.stderr


def test_a_fence_indented_three_spaces_is_still_a_fence(tmp_path: Path) -> None:
    notes = FENCED_NOTES.replace("```hcl\n", "   ```hcl\n")
    result, _ = _run(tmp_path, _finished_milestone(), **_notes(tmp_path, notes))
    assert result.returncode == 10, result.stderr
    body = _release_body(result)
    assert "## a comment in the snippet, not a section\nreplicas = 2\n```" in body
    assert "Already done." not in body


UNCLOSED_NOTES = """# Prod notes

## Pending

### Set the replica count (#300)

```hcl
replicas = 2

## Done

### An older step (#100)

```bash
make promote
```

Already done.
"""


def test_an_unclosed_fence_doesnt_pull_done_into_the_release_issue(tmp_path: Path) -> None:
    # The `hcl` fence never closes, so it would hide `## Done`, and Done's own fence pair
    # then rebalances it, leaving nothing open at the end. Pending still stops at
    # `## Done`, and the run log names the fence to close.
    result, _ = _run(tmp_path, _finished_milestone(), **_notes(tmp_path, UNCLOSED_NOTES))
    assert result.returncode == 10, result.stderr
    body = _release_body(result)
    section = body[body.index("**Before you deploy**") : body.index("**Deploy:**")]
    assert "### Set the replica count (#300)" in section
    assert "replicas = 2" in section
    assert "## Done" not in body
    assert "An older step" not in body
    assert "Already done." not in body
    assert "warning: prod-notes.md has a code fence at line 7 that never closes" in result.stderr


def test_an_unclosed_fence_under_done_only_warns(tmp_path: Path) -> None:
    notes = PROD_NOTES + "\n```bash\nmake promote\n"
    result, _ = _run(tmp_path, _finished_milestone(), **_notes(tmp_path, notes))
    assert result.returncode == 10, result.stderr
    body = _release_body(result)
    assert "### Add the admin's older URL (#258)" in body
    assert "An older step" not in body
    assert "has a code fence at line 19 that never closes" in result.stderr


def test_an_unclosed_fence_before_the_first_entry_still_warns(tmp_path: Path) -> None:
    # The fence swallows the only `### ` line, so Pending looks empty and the release
    # issue gets no section at all. Only the warning shows something went wrong, and the
    # check on the repo's own file below relies on it.
    stray = "```text\nA snippet left open.\n\n### Add the admin"
    notes = PROD_NOTES.replace("### Add the admin", stray)
    result, _ = _run(tmp_path, _finished_milestone(), **_notes(tmp_path, notes))
    assert result.returncode == 10, result.stderr
    assert "Before you deploy" not in _release_body(result)
    assert "warning: prod-notes.md has a code fence at line 7 that never closes" in result.stderr


def _release(n: int, body: str = "", ms: str = "M1 Basics") -> dict[str, Any]:
    return {**_issue(n, "release", title=f"Release {ms.split()[0]} to prod"), "body": body}


def _note_acts(result: subprocess.CompletedProcess[str]) -> list[str]:
    return _calls(result, "gh issue comment") + _calls(result, "gh issue edit")


def test_open_release_issue_gets_the_pending_notes_once(tmp_path: Path) -> None:
    # Only the newest open release issue: a promotion takes everything, so that's the one
    # Eddie deploys from, and four copies of the same note would be noise.
    issues = [_release(85), _release(211, "Old body", ms="M4 Sync")]
    result, _ = _run(tmp_path / "a", _state(issues), **_notes(tmp_path, PROD_NOTES))
    assert result.returncode == 0, result.stderr
    acts = _note_acts(result)
    assert len(acts) == 2, acts
    comment, edit = acts
    assert comment.startswith("gh issue comment 211 -R o/r --body-file <<< ")
    assert "**Before you deploy**" in comment
    assert "### Add the admin's older URL (#258)" in comment
    # The marker goes in the body, which every pass reads anyway, so no pass reads comments.
    assert edit.startswith("gh issue edit 211 -R o/r --body-file <<< Old body")
    marker = edit[edit.index("<!-- prod-notes: ") :]

    # The next pass sees the marker and posts nothing.
    issues = [_release(85), _release(211, f"Old body\n\n{marker}", ms="M4 Sync")]
    result, _ = _run(tmp_path / "b", _state(issues), **_notes(tmp_path, PROD_NOTES))
    assert result.returncode == 0, result.stderr
    assert _note_acts(result) == []


def test_changed_notes_are_posted_again(tmp_path: Path) -> None:
    stale = "Old body\n\n<!-- prod-notes: 1234 -->"
    result, _ = _run(tmp_path, _state([_release(211, stale)]), **_notes(tmp_path, PROD_NOTES))
    assert result.returncode == 0, result.stderr
    acts = _note_acts(result)
    assert acts[0].startswith("gh issue comment 211 ")
    # The old marker is replaced, not stacked.
    assert acts[1].count("<!-- prod-notes: ") == 1
    assert "1234" not in acts[1]


def test_old_marker_goes_from_a_body_edited_on_the_web(tmp_path: Path) -> None:
    # The web editor saves CRLF line endings; no stray \r is left where the marker was.
    stale = "Old body\r\n\r\n<!-- prod-notes: 1234 -->\r\n"
    result, _ = _run(tmp_path, _state([_release(211, stale)]), **_notes(tmp_path, PROD_NOTES))
    assert result.returncode == 0, result.stderr
    (edit,) = _calls(result, "gh issue edit 211")
    assert edit.startswith("gh issue edit 211 -R o/r --body-file <<< Old body\n\n<!-- prod-notes: ")


def test_no_notes_comment_without_pending_notes(tmp_path: Path) -> None:
    result, _ = _run(tmp_path, _state([_release(211)]), **_notes(tmp_path, NO_PENDING))
    assert result.returncode == 0, result.stderr
    assert _note_acts(result) == []


@pytest.mark.parametrize("failing", ["issue comment", "issue edit"])
def test_a_failed_notes_update_files_a_pipeline_bug(tmp_path: Path, failing: str) -> None:
    # Not a dry run, so the comment and the edit really reach the fake gh, which fails one.
    bug_args = tmp_path / "bug-args"
    result, calls = _run(
        tmp_path / "run",
        _state([_release(211, "Old body")]),
        DRY_RUN="false",
        FAKE_GH_FAIL=failing,
        FAKE_BUG_ARGS=str(bug_args),
        **_notes(tmp_path, PROD_NOTES),
    )
    assert result.returncode == 0, result.stderr  # the rest of the pass carries on
    filed = [json.loads(ln) for ln in bug_args.read_text().splitlines()]
    (bug,) = [a for a in filed if "--step" in a]
    assert bug[bug.index("--step") + 1] == "prod-notes"
    error = Path(bug[bug.index("--error-file") + 1]).read_text()
    assert error.startswith("prod-notes: posting the prod notes on the release issue failed")
    assert f"HTTP 502: Bad Gateway ({failing} 211)" in error  # what gh said goes in the bug
    assert "posting the prod notes on #211 failed" in result.stdout
    if failing == "issue comment":
        # The marker isn't saved after a failed comment, so the fixed step posts it again.
        assert not [c for c in calls if c.startswith("issue edit 211")]


def test_notes_wait_while_their_pipeline_bug_is_open(tmp_path: Path) -> None:
    # The pass after a failure sees the open bug and leaves the release issue alone, rather
    # than failing again and filing a repeat of the same bug.
    bug_args = tmp_path / "bug-args"
    issues = [_release(211, "Old body"), _bug(7, "prod-notes", "in-progress")]
    result, _ = _run(
        tmp_path / "run",
        _state(issues),
        FAKE_OPEN_STEPS="prod-notes\n",
        FAKE_BUG_ARGS=str(bug_args),
        **_notes(tmp_path, PROD_NOTES),
    )
    assert result.returncode == 0, result.stderr
    assert _note_acts(result) == []
    assert "not posting the prod notes on #211 while their pipeline bug is open" in result.stdout
    assert "--step" not in bug_args.read_text()  # read the open bugs, filed none


def _prod_notes_problems(tmp_path: Path, notes: Path) -> list[str]:
    """What would keep a Pending entry of `notes` out of the release issue.

    A fence left open is one: the orchestrator warns, but only in its own log. A stray
    fence can also be closed by the end of a later snippet, so nothing is left open and
    there's no warning, yet the headings in between are code and Pending looks empty. So
    every `### ` line a plain reading puts under Pending has to reach the release issue.
    """
    result, _ = _run(tmp_path, _finished_milestone(), PROD_NOTES=str(notes))
    assert result.returncode == 10, result.stderr
    body = _release_body(result)
    problems = [ln for ln in result.stderr.splitlines() if "never closes" in ln]
    lines = notes.read_text().splitlines()
    if "## Pending" in lines:
        pending = lines[lines.index("## Pending") + 1 :]
        pending = pending[: pending.index("## Done")] if "## Done" in pending else pending
        problems += [
            f"{h!r} is under Pending but not in the release issue"
            for h in pending
            if h.startswith("### ") and h not in body
        ]
    return problems


def test_the_prod_notes_check_catches_a_fence_left_open(tmp_path: Path) -> None:
    notes = tmp_path / "prod-notes.md"
    notes.write_text(PROD_NOTES + "\n```bash\nmake promote\n")
    assert _prod_notes_problems(tmp_path / "run", notes) == [
        "orchestrator: warning: prod-notes.md has a code fence at line 19 that never closes"
    ]


def test_the_prod_notes_check_catches_a_stray_fence_a_later_snippet_closes(
    tmp_path: Path,
) -> None:
    # The stray ```text is closed by the bare ``` that ends the bash snippet (```bash is
    # content inside it), and the hcl pair balances, so no fence is left open.
    notes = tmp_path / "prod-notes.md"
    notes.write_text(
        FENCED_NOTES.replace("### Set the replica", "```text\n### Set the replica").replace(
            "```hcl\n", "```bash\nmake promote\n```\n\n```hcl\n"
        )
    )
    assert _prod_notes_problems(tmp_path / "run", notes) == [
        "'### Set the replica count (#300)' is under Pending but not in the release issue"
    ]


def test_the_repos_prod_notes_show_every_pending_entry(tmp_path: Path) -> None:
    # Failing here stops a broken file at merge, rather than at release time, when the
    # only sign is a warning in a log Eddie doesn't read.
    notes = SCRIPTS.parents[1] / "docs" / "prod-notes.md"
    assert notes.is_file()
    assert _prod_notes_problems(tmp_path, notes) == [], (
        "fix docs/prod-notes.md so the release issue shows every Pending entry"
    )


def test_the_repos_prod_notes_list_the_admin_host_step(tmp_path: Path) -> None:
    notes = SCRIPTS.parents[1] / "docs" / "prod-notes.md"
    result, _ = _run(tmp_path, _finished_milestone(), PROD_NOTES=str(notes))
    assert result.returncode == 10, result.stderr
    body = _release_body(result)
    assert "### Add the admin's older URL to `prod.tfvars` (#258)" in body
    assert 'admin_extra_hosts = ["admin-<hash>-nw.a.run.app"]' in body
