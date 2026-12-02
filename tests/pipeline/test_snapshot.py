"""snapshot.py: the pipeline's state in a few batch calls, as one JSON document.

A fake gh answers each call with a canned response shaped like GitHub's, and logs the
call, so the tests check both the snapshot and how many API calls it took.
"""

import json
import os
import subprocess
from pathlib import Path
from typing import Any

from tests.pipeline.flaky_gh import ERROR, make_flaky

SCRIPT = Path(__file__).resolve().parents[2] / "pipeline" / "scripts" / "snapshot.py"

FAKE_GH = r"""#!/usr/bin/env python3
import json, os, sys

args = sys.argv[1:]
with open(os.environ["FAKE_LOG"], "a") as f:
    f.write(json.dumps(args) + "\n")
with open(os.environ["FAKE_RESPONSES"]) as f:
    responses = json.load(f)

def opt(name):
    return args[args.index(name) + 1] if name in args else None

fields = dict(args[i + 1].split("=", 1) for i, a in enumerate(args) if a in ("-f", "-F"))
if args[:2] == ["api", "rate_limit"]:
    key = "rate_limit"
elif args[:2] == ["api", "graphql"]:
    kind = "prs" if "pullRequests" in fields["query"] else "issues"
    key = f"graphql_{kind}_{fields.get('cursor', 'first')}"
elif args[:2] == ["run", "list"]:
    key = "runs_" + opt("--workflow")
elif args[:2] == ["run", "view"]:
    key = "jobs_" + args[2]
elif args[:2] == ["pr", "list"]:
    key = "pr_list_" + opt("--state") + "_" + opt("--label")
else:
    sys.exit(f"fake gh: unexpected call {args}")
if key not in responses:
    sys.exit(f"fake gh: no response for {key}")
data = responses[key]
if args[:2] == ["run", "list"] and opt("--status"):
    # GitHub answers a filtered listing from a search index that can lag the runs by
    # half an hour. A test sets index_<workflow> to what that stale index holds.
    data = responses.get("index_" + opt("--workflow"), data)
    data = [r for r in data if r.get("status") == opt("--status")]
if args[:2] == ["run", "list"]:
    data = data[: int(opt("--limit") or 20)]
print(json.dumps(data))
"""


def _labels(*names: str) -> dict[str, Any]:
    return {"nodes": [{"name": n} for n in names]}


def _rate(core: int, graphql: int = 4000) -> dict[str, Any]:
    return {
        "resources": {
            "core": {"limit": 1000, "remaining": core, "reset": 1800000000},
            "graphql": {"limit": 1000, "remaining": graphql, "reset": 1800000900},
        }
    }


def _pr_node(
    n: int, sha: str, contexts: list[dict[str, str]] | None, tip: str | None = None
) -> dict[str, Any]:
    status = None if contexts is None else {"contexts": contexts}
    return {
        "number": n,
        "title": f"PR {n}",
        "body": f"<!-- why: because {n} -->",
        "headRefName": f"claude/issue-{n - 10}",
        "headRefOid": sha,
        "mergeable": "MERGEABLE",
        "mergeStateStatus": "CLEAN",
        "updatedAt": f"2026-11-29T09:{n:02d}:00Z",
        "labels": _labels("agent-pr", "fix-1"),
        "comments": {"totalCount": 3},
        "headRef": {"target": {"oid": tip or sha, "status": status}},
    }


def _issue_node(n: int, *labels: str, milestone: str | None = "M1 Basics") -> dict[str, Any]:
    return {
        "number": n,
        "state": "OPEN",
        "title": f"Issue {n}",
        "body": f"Depends on #{n - 1}",
        "updatedAt": f"2026-11-29T10:{n:02d}:00Z",
        "labels": _labels(*labels),
        "milestone": {"title": milestone} if milestone else None,
    }


def _responses() -> dict[str, Any]:
    page = {"hasNextPage": False, "endCursor": None}
    contexts = [
        {"context": "agent-review", "state": "SUCCESS"},
        {"context": "agent-arbiter", "state": "FAILURE"},
        {"context": "rebase-clean", "state": "ERROR"},
        {"context": "other", "state": "PENDING"},
    ]
    return {
        "rate_limit": _rate(800),
        # #3 merged long ago, so it isn't among the newest merged PRs, but it still waits.
        "pr_list_merged_followups-pending": [{"number": 9}, {"number": 3}],
        "graphql_prs_first": {
            "data": {
                "repository": {
                    "open": {
                        "pageInfo": page,
                        "nodes": [_pr_node(21, "aaa", contexts), _pr_node(20, "bbb", None)],
                    },
                    "merged": {
                        "nodes": [
                            {
                                "number": 9,
                                "headRefName": "claude/issue-3",
                                "mergeCommit": {"oid": "m9"},
                                "labels": _labels("agent-pr", "followups-pending"),
                            },
                            {
                                "number": 8,
                                "headRefName": "claude/issue-2",
                                "mergeCommit": None,
                                "labels": _labels("agent-pr"),
                            },
                        ]
                    },
                }
            }
        },
        "graphql_issues_first": {
            "data": {
                "repository": {
                    "issues": {
                        "pageInfo": {"hasNextPage": True, "endCursor": "c1"},
                        "nodes": [_issue_node(11, "ready", "kind:chunk")],
                    },
                    "milestones": {"nodes": [{"title": "M2 Next"}, {"title": "M1 Basics"}]},
                }
            }
        },
        "graphql_issues_c1": {
            "data": {
                "repository": {
                    "issues": {
                        "pageInfo": page,
                        "nodes": [_issue_node(10, "verifying", milestone=None)],
                    },
                    "milestones": {"nodes": []},
                }
            }
        },
        "runs_ci.yml": [
            # Newest first, as gh lists them. A pull_request run never counts.
            {
                "headSha": "aaa",
                "status": "completed",
                "conclusion": "failure",
                "event": "pull_request",
                "databaseId": 303,
                "startedAt": "2026-11-29T10:03:00Z",
            },
            {
                "headSha": "aaa",
                "status": "in_progress",
                "conclusion": "",
                "event": "push",
                "databaseId": 302,
                "startedAt": "2026-11-29T10:02:00Z",
            },
            {
                "headSha": "aaa",
                "status": "completed",
                "conclusion": "success",
                "event": "push",
                "databaseId": 301,
                "startedAt": "2026-11-29T10:01:00Z",
            },
        ],
        "runs_agent.yml": [
            {
                "databaseId": 401,
                "displayTitle": "Agent review #21",
                "status": "in_progress",
                "event": "workflow_dispatch",
            },
            {
                "databaseId": 402,
                "displayTitle": "Agent build #11",
                "status": "queued",
                "event": "workflow_dispatch",
            },
            {
                "databaseId": 400,
                "displayTitle": "Agent fix #20",
                "status": "completed",
                "event": "workflow_dispatch",
                "updatedAt": "2026-11-29T09:58:00Z",
            },
        ],
        "jobs_401": {
            "jobs": [
                {"name": "brief", "status": "completed", "conclusion": "success"},
                {"name": "publish", "status": "completed", "conclusion": "skipped"},
                {"name": "hand-back", "status": "in_progress", "conclusion": ""},
            ]
        },
        "jobs_402": {"jobs": []},
        "runs_deploy-staging.yml": [
            {
                "status": "queued",
                "conclusion": "",
                "headSha": "d4",
                "databaseId": 504,
                "url": "u4",
                "createdAt": "2026-11-29T10:04:00Z",
            },
            {
                "status": "in_progress",
                "conclusion": "",
                "headSha": "d3",
                "databaseId": 503,
                "url": "u3",
                "createdAt": "2026-11-29T10:03:00Z",
            },
            {
                "status": "completed",
                "conclusion": "failure",
                "headSha": "d2",
                "databaseId": 502,
                "url": "u2",
                "createdAt": "2026-11-29T10:02:00Z",
            },
            {
                "status": "completed",
                "conclusion": "success",
                "headSha": "d1",
                "databaseId": 501,
                "url": "u1",
                "createdAt": "2026-11-29T10:01:00Z",
            },
        ],
    }


def _run(
    tmp_path: Path, responses: dict[str, Any], *args: str
) -> tuple[dict[str, Any], list[list[str]]]:
    result, calls = _call(tmp_path, responses, *args)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout), calls


def _call(
    tmp_path: Path, responses: dict[str, Any], *args: str, flaky: tuple[str, int] | None = None
) -> tuple[subprocess.CompletedProcess[str], list[list[str]]]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "gh").write_text(FAKE_GH)
    (bin_dir / "gh").chmod(0o755)
    if flaky:
        make_flaky(bin_dir, *flaky)
    (tmp_path / "responses.json").write_text(json.dumps(responses))
    log = tmp_path / "calls.log"
    log.touch()
    result = subprocess.run(
        ["python3", "-I", str(SCRIPT), *args],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
        env={
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "GITHUB_REPOSITORY": "o/r",
            "FAKE_LOG": str(log),
            "FAKE_RESPONSES": str(tmp_path / "responses.json"),
            "RETRY_SLEEP": "0",
        },
    )
    calls = [json.loads(ln) for ln in log.read_text().splitlines()]
    return result, calls


def test_snapshot_shapes_from_fixture(tmp_path: Path) -> None:
    snap, calls = _run(tmp_path, _responses())

    # The lower of the two budgets: the REST and GraphQL limits are counted apart.
    assert snap["rate_remaining"] == 800
    assert snap["rate_reset"] == 1800000000

    pr21, pr20 = snap["prs"]
    assert pr21 == {
        "number": 21,
        "title": "PR 21",
        "body": "<!-- why: because 21 -->",
        "headRefName": "claude/issue-11",
        "headRefOid": "aaa",
        "labels": [{"name": "agent-pr"}, {"name": "fix-1"}],
        "mergeable": "MERGEABLE",
        "mergeStateStatus": "CLEAN",
        "statuses": {
            "agent-review": "success",
            "agent-arbiter": "failure",
            "rebase-clean": "error",
        },
        # The newest push or dispatch run for the head, as `gh run list --commit` gave it.
        "ci": {
            "status": "in_progress",
            "conclusion": "",
            "event": "push",
            "databaseId": 302,
            "startedAt": "2026-11-29T10:02:00Z",
        },
        "comments_count": 3,
        "updatedAt": "2026-11-29T09:21:00Z",
    }
    # No statuses on the head, and no CI run in the listing for it.
    assert pr20["statuses"] == {"agent-review": None, "agent-arbiter": None, "rebase-clean": None}
    assert pr20["ci"] is None
    # The merge commit tells the orchestrator whether a deploy has taken the PR yet.
    assert snap["merged_prs"] == [
        {
            "number": 9,
            "headRefName": "claude/issue-3",
            "mergeCommit": "m9",
            "labels": [{"name": "agent-pr"}, {"name": "followups-pending"}],
        },
        {
            "number": 8,
            "headRefName": "claude/issue-2",
            "mergeCommit": None,
            "labels": [{"name": "agent-pr"}],
        },
    ]

    # Every merged PR still waiting for its follow-ups, however old, oldest first.
    assert snap["followups_pending"] == [3, 9]
    search = ["pr", "list", "-R", "o/r", "--state", "merged", "--label", "followups-pending"]
    assert [c[: len(search)] for c in calls if c[:2] == ["pr", "list"]] == [search]

    # Both pages of issues, newest first as GitHub gave them.
    assert snap["issues"] == [
        {
            "number": 11,
            "state": "OPEN",
            "title": "Issue 11",
            "body": "Depends on #10",
            "updatedAt": "2026-11-29T10:11:00Z",
            "labels": [{"name": "ready"}, {"name": "kind:chunk"}],
            "milestone": {"title": "M1 Basics"},
        },
        {
            "number": 10,
            "state": "OPEN",
            "title": "Issue 10",
            "body": "Depends on #9",
            "updatedAt": "2026-11-29T10:10:00Z",
            "labels": [{"name": "verifying"}],
            "milestone": None,
        },
    ]
    assert snap["milestones"] == [{"title": "M2 Next"}, {"title": "M1 Basics"}]

    # Only runs that haven't completed, by status (queued first), each with whether its
    # publish job is done.
    assert snap["runs"] == [
        {
            "databaseId": 402,
            "displayTitle": "Agent build #11",
            "mode": "build",
            "number": 11,
            "status": "queued",
            "event": "workflow_dispatch",
            "updatedAt": None,
            "publish_done": False,
        },
        {
            "databaseId": 401,
            "displayTitle": "Agent review #21",
            "mode": "review",
            "number": 21,
            "status": "in_progress",
            "event": "workflow_dispatch",
            "updatedAt": None,
            "publish_done": True,
        },
    ]
    # Runs that have completed, with when: a PR or issue changed by its own run's hand-back
    # isn't taken for one with a new run starting.
    assert snap["recent_runs"] == [
        {"mode": "fix", "number": 20, "updatedAt": "2026-11-29T09:58:00Z"}
    ]

    assert snap["deploys"] == {
        "last_success_sha": "d1",
        "last_conclusion": "failure",
        "last_decisive_conclusion": "failure",
        "last": {
            "conclusion": "failure",
            "headSha": "d2",
            "databaseId": 502,
            "url": "u2",
            "createdAt": "2026-11-29T10:02:00Z",
        },
        "last_decisive": {
            "conclusion": "failure",
            "headSha": "d2",
            "databaseId": 502,
            "url": "u2",
            "createdAt": "2026-11-29T10:02:00Z",
        },
        "running": True,
        "pending": True,
    }

    assert snap["runs_complete"] is True

    # Thirteen batch calls (the issues took two pages here, so 14), plus one per run in
    # flight. Agent runs are listed once per status that hasn't completed, so a long run
    # can't fall off the end of one listing of every run, and once unfiltered, because the
    # filtered listings can lag.
    batch = [c for c in calls if c[:2] != ["run", "view"]]
    assert len(batch) == 14
    assert [c[2] for c in calls if c[:2] == ["run", "view"]] == ["402", "401"]
    agent = [c for c in calls if c[:2] == ["run", "list"] and "agent.yml" in c]
    statuses = [
        (c[c.index("--status") + 1] if "--status" in c else None, c[c.index("--limit") + 1])
        for c in agent
    ]
    # In lifecycle order: a run that moves on between two calls is seen in the later one.
    assert statuses == [
        ("requested", "100"),
        ("pending", "100"),
        ("waiting", "100"),
        ("queued", "100"),
        ("in_progress", "100"),
        ("completed", "100"),
        (None, "100"),
    ]


def _agent_run(n: int, status: str, title: str = "") -> dict[str, Any]:
    return {
        "databaseId": 1000 + n,
        "displayTitle": title or f"Agent build #{n}",
        "status": status,
        "event": "workflow_dispatch",
        "updatedAt": "2026-11-29T09:00:00Z",
    }


def test_long_run_is_listed_however_many_runs_finished_since(tmp_path: Path) -> None:
    # 130 runs finished after a build that is still going. A single listing of the latest
    # 100 runs would miss it, and the orchestrator would start a second build of #77.
    responses = _responses()
    done = [_agent_run(n, "completed", f"Agent review #{n}") for n in range(100, 230)]
    responses["runs_agent.yml"] = [*done, _agent_run(77, "in_progress"), _agent_run(78, "waiting")]
    responses["jobs_1077"] = {"jobs": []}
    responses["jobs_1078"] = {"jobs": []}
    snap, _ = _run(tmp_path, responses)
    assert [r["number"] for r in snap["runs"]] == [78, 77]  # waiting is listed before in_progress
    assert snap["runs_complete"] is True
    assert len(snap["recent_runs"]) == 100


def test_runs_the_status_index_has_not_caught_up_with_are_listed(tmp_path: Path) -> None:
    # On 2 December GitHub's filtered run listings lagged half an hour behind and listed
    # nothing in flight. The orchestrator took build #354, running for 15 minutes, as dead
    # and started it twice more. The newest runs, unfiltered, say what is really going on.
    responses = _responses()
    old_done = [_agent_run(n, "completed", f"Agent review #{n}") for n in range(100, 110)]
    responses["index_agent.yml"] = [
        _agent_run(60, "queued"),  # the index still has it queued; it has since finished
        *old_done,
    ]
    responses["runs_agent.yml"] = [
        _agent_run(354, "in_progress"),  # started after the index stopped
        _agent_run(355, "pending", "Agent review #355"),
        _agent_run(60, "completed"),
        *old_done,
    ]
    responses["jobs_1354"] = {"jobs": []}
    responses["jobs_1355"] = {"jobs": []}
    snap, calls = _run(tmp_path, responses)
    assert sorted(r["number"] for r in snap["runs"]) == [354, 355]
    assert {r["number"]: r["status"] for r in snap["runs"]} == {354: "in_progress", 355: "pending"}
    assert snap["runs_complete"] is True
    # The finished run counts as finished, so its own hand-back isn't taken for a new start.
    assert {"mode": "build", "number": 60, "updatedAt": "2026-11-29T09:00:00Z"} in snap[
        "recent_runs"
    ]
    unfiltered = [
        c for c in calls if c[:2] == ["run", "list"] and "agent.yml" in c and "--status" not in c
    ]
    assert len(unfiltered) == 1
    assert unfiltered[0][unfiltered[0].index("--limit") + 1] == "100"


def test_index_too_far_behind_the_newest_runs_fails_closed(tmp_path: Path) -> None:
    # The newest 100 runs, unfiltered, don't reach back to any run the index knows about.
    # A long build may sit in the gap between them, so the listing can't be trusted.
    responses = _responses()
    responses["index_agent.yml"] = [_agent_run(n, "completed") for n in range(10)]
    responses["runs_agent.yml"] = [
        *[_agent_run(n, "completed", f"Agent review #{n}") for n in range(100, 200)],
        _agent_run(77, "in_progress"),
        *[_agent_run(n, "completed") for n in range(10)],
    ]
    snap, calls = _run(tmp_path, responses)
    assert snap["runs_complete"] is False
    assert not [c for c in calls if c[:2] == ["run", "view"]]


def test_full_page_of_runs_fails_closed(tmp_path: Path) -> None:
    # A full page may hide more runs. The snapshot says so, and doesn't spend a call per run
    # reading jobs it can't trust the count of: every listed run counts as still publishing.
    responses = _responses()
    responses["runs_agent.yml"] = [_agent_run(n, "queued") for n in range(100)]
    snap, calls = _run(tmp_path, responses)
    assert snap["runs_complete"] is False
    assert len(snap["runs"]) == 100
    assert not any(r["publish_done"] for r in snap["runs"])
    assert not [c for c in calls if c[:2] == ["run", "view"]]


def test_snapshot_stops_after_the_budget_when_it_is_low(tmp_path: Path) -> None:
    # A low budget isn't spent on reading state that the pass won't act on.
    responses = _responses()
    responses["rate_limit"] = _rate(core=900, graphql=150)
    snap, calls = _run(tmp_path, responses, "--stop-below", "200")
    assert snap["rate_remaining"] == 150
    assert snap["rate_reset"] == 1800000900
    assert snap["prs"] == [] and snap["issues"] == [] and snap["runs"] == []
    assert snap["followups_pending"] == []
    # Nothing was listed, so nothing may be read as "no run in flight".
    assert snap["runs_complete"] is False
    assert calls == [["api", "rate_limit"]]


def test_snapshot_with_no_deploys(tmp_path: Path) -> None:
    responses = _responses()
    responses["runs_deploy-staging.yml"] = []
    snap, _ = _run(tmp_path, responses)
    assert snap["deploys"] == {
        "last_success_sha": None,
        "last_conclusion": None,
        "last_decisive_conclusion": None,
        "last": None,
        "last_decisive": None,
        "running": False,
        "pending": False,
    }


def test_cancelled_deploy_does_not_hide_a_failure(tmp_path: Path) -> None:
    # A deploy cancelled after a failure didn't fix anything, so staging is still broken.
    responses = _responses()
    cancelled = {**responses["runs_deploy-staging.yml"][2], "conclusion": "cancelled"}
    responses["runs_deploy-staging.yml"][2:2] = [{**cancelled, "databaseId": 599}]
    snap, _ = _run(tmp_path, responses)
    assert snap["deploys"]["last_conclusion"] == "cancelled"
    assert snap["deploys"]["last_decisive_conclusion"] == "failure"
    # The failed run itself, which the deploy-failure bug is about.
    assert snap["deploys"]["last_decisive"]["databaseId"] == 502

    # Nor does a skipped one.
    responses["runs_deploy-staging.yml"][2]["conclusion"] = "skipped"
    (tmp_path / "skipped").mkdir()
    snap, _ = _run(tmp_path / "skipped", responses)
    assert snap["deploys"]["last_decisive_conclusion"] == "failure"


def test_statuses_only_from_the_head(tmp_path: Path) -> None:
    # The branch's tip isn't the PR's head (or the branch is gone): an approval on another
    # commit must not count, so statuses are left for the orchestrator to read itself.
    responses = _responses()
    approved = [{"context": "agent-review", "state": "SUCCESS"}]
    stale = _pr_node(21, "aaa", approved, tip="older")
    gone = {**_pr_node(20, "bbb", approved), "headRef": None}
    responses["graphql_prs_first"]["data"]["repository"]["open"]["nodes"] = [stale, gone]
    snap, _ = _run(tmp_path, responses)
    assert [p["statuses"] for p in snap["prs"]] == [None, None]


def test_snapshot_retries_a_call_that_fails_for_a_moment(tmp_path: Path) -> None:
    result, _ = _call(tmp_path, _responses(), flaky=("api graphql", 1))
    assert result.returncode == 0, result.stderr
    assert ERROR in result.stderr  # the failure that was retried is still reported
    assert [p["number"] for p in json.loads(result.stdout)["prs"]]


def test_snapshot_reports_what_gh_said_when_a_call_keeps_failing(tmp_path: Path) -> None:
    result, _ = _call(tmp_path, _responses(), flaky=("api graphql", 99))
    assert result.returncode != 0
    assert f"snapshot: gh api graphql failed: {ERROR}" in result.stderr
    assert result.stdout == ""  # no half-read state for the orchestrator to act on
