"""Read the pipeline's state once per pass, in a few batch calls, and print it as JSON.

The workflow token shares about 1,000 requests an hour across every run in the repo, so
orchestrate.sh reads everything it needs here instead of making a call per PR or issue.
That is thirteen calls: the rate limit, one GraphQL query for PRs, one for issues (a page
per 100 open issues), a search for merged PRs labelled followups-pending, run listings for
ci.yml and deploy-staging.yml, and seven for agent.yml (one per status a run has before it
completes, one of recently completed runs, and one of the newest runs unfiltered, because
the filtered ones can lag). Each agent run still in flight costs one
more call, to see whether its publish job is done.

CI comes from the ci.yml run listing, joined on the head SHA, rather than from GraphQL
check suites: the listing has the run's event, ID and start time, which the orchestrator
uses to ignore pull_request runs, rerun cancelled ones and spot stuck ones. A head whose
run is too old for the listing has "ci": null, and the orchestrator looks it up itself.

Output: {rate_remaining, rate_reset, prs, merged_prs, followups_pending, issues, milestones,
runs, runs_complete, recent_runs, deploys}.
Labels keep gh's [{"name": ...}] shape, so the orchestrator's jq helpers work on them.

Usage: snapshot.py [--stop-below N]   (below N requests left, read nothing else)
Env: GITHUB_REPOSITORY, GH_TOKEN.
"""

import argparse
import importlib.util
import json
import os
import re
import sys
from pathlib import Path
from typing import Any

TITLE = re.compile(r"^Agent (\S+) #(\d+)$")
CI_EVENTS = ("push", "workflow_dispatch")
CONTEXTS = ("agent-review", "agent-arbiter", "rebase-clean")
# Every status an agent.yml run has before it completes, in lifecycle order, so a run that
# moves on between two calls is caught by the later one. And the page size per status.
LIVE_STATUSES = ("requested", "pending", "waiting", "queued", "in_progress")
RUNS_PAGE = 100
RUN_FIELDS = "databaseId,displayTitle,status,event,updatedAt"

PRS_QUERY = """
query($owner: String!, $name: String!, $cursor: String) {
  repository(owner: $owner, name: $name) {
    open: pullRequests(states: OPEN, first: 100, after: $cursor,
                       orderBy: {field: CREATED_AT, direction: DESC}) {
      pageInfo { hasNextPage endCursor }
      nodes {
        number title body headRefName headRefOid mergeable mergeStateStatus updatedAt
        labels(first: 100) { nodes { name } }
        comments { totalCount }
        headRef { target { ... on Commit { oid status { contexts { context state } } } } }
      }
    }
    merged: pullRequests(states: MERGED, first: 100,
                         orderBy: {field: CREATED_AT, direction: DESC}) {
      nodes { number headRefName mergeCommit { oid } labels(first: 100) { nodes { name } } }
    }
  }
}
"""

ISSUES_QUERY = """
query($owner: String!, $name: String!, $cursor: String) {
  repository(owner: $owner, name: $name) {
    issues(states: OPEN, first: 100, after: $cursor,
           orderBy: {field: CREATED_AT, direction: DESC}) {
      pageInfo { hasNextPage endCursor }
      nodes {
        number state title body updatedAt
        labels(first: 100) { nodes { name } }
        milestone { title }
      }
    }
    milestones(first: 100, states: [OPEN, CLOSED]) { nodes { title } }
  }
}
"""


def _sibling(name: str) -> Any:
    # python3 -I leaves this script's directory off sys.path, so load it by path.
    spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name(f"{name}.py"))
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_gh = _sibling("gh_retry").caller("snapshot")


def gh(*args: str) -> Any:
    """gh's JSON output. Every call here is a read, so a failed one is tried again."""
    return json.loads(_gh(*args))


def rate(repo_limits: dict[str, Any]) -> tuple[int, int]:
    """The lower of the REST and GraphQL budgets, and when it resets."""
    buckets = [repo_limits["resources"][b] for b in ("core", "graphql")]
    low = min(buckets, key=lambda b: int(b["remaining"]))
    return int(low["remaining"]), int(low["reset"])


def graphql(query: str, owner: str, name: str) -> list[dict[str, Any]]:
    """Every page of the query's repository, first page first."""
    pages, cursor = [], None
    while True:
        args = ["api", "graphql", "-f", f"query={query}", "-f", f"owner={owner}"]
        args += ["-f", f"name={name}"]
        if cursor:
            args += ["-f", f"cursor={cursor}"]
        repo = gh(*args)["data"]["repository"]
        pages.append(repo)
        info = (repo.get("open") or repo.get("issues") or {}).get("pageInfo") or {}
        if not info.get("hasNextPage"):
            return pages
        cursor = info["endCursor"]


def _labels(node: dict[str, Any]) -> list[dict[str, str]]:
    return [{"name": lb["name"]} for lb in node["labels"]["nodes"]]


def head_ci(ci_runs: list[dict[str, Any]], sha: str) -> dict[str, Any] | None:
    """The newest push or dispatch CI run for a commit, as `gh run list --commit` gave it."""
    for r in ci_runs:
        if r.get("headSha") == sha and r.get("event") in CI_EVENTS:
            keys = ("status", "conclusion", "event", "databaseId", "startedAt")
            return {k: r.get(k) for k in keys}
    return None


def shape_pr(node: dict[str, Any], ci_runs: list[dict[str, Any]]) -> dict[str, Any]:
    # Statuses from the branch's tip, and only when that tip is the PR's head. Anything else
    # (the branch is gone, or moved since GitHub recorded the head) gives null, and the
    # orchestrator reads them for the exact head itself: an older commit's approval must
    # never pass for the head's.
    target = (node.get("headRef") or {}).get("target") or {}
    statuses: dict[str, str | None] | None = None
    if target.get("oid") == node["headRefOid"]:
        contexts = (target.get("status") or {}).get("contexts", [])
        states = {c["context"]: c["state"].lower() for c in contexts}
        statuses = {c: states.get(c) for c in CONTEXTS}
    return {
        "number": node["number"],
        "title": node["title"],
        "body": node["body"],
        "headRefName": node["headRefName"],
        "headRefOid": node["headRefOid"],
        "labels": _labels(node),
        "mergeable": node["mergeable"],
        "mergeStateStatus": node["mergeStateStatus"],
        "statuses": statuses,
        "ci": head_ci(ci_runs, node["headRefOid"]),
        "comments_count": node["comments"]["totalCount"],
        # A PR touched in the last minutes may have a run that isn't listed yet.
        "updatedAt": node.get("updatedAt"),
    }


def shape_issue(node: dict[str, Any]) -> dict[str, Any]:
    keys = ("number", "state", "title", "body")
    return {
        **{k: node[k] for k in keys},
        # A fresh in-progress label marks a build whose run may not be listed yet.
        "updatedAt": node.get("updatedAt"),
        "labels": _labels(node),
        "milestone": node["milestone"],
    }


def shape_run(run: dict[str, Any], jobs: list[dict[str, Any]]) -> dict[str, Any]:
    m = TITLE.match(run.get("displayTitle", ""))
    return {
        "databaseId": run["databaseId"],
        "displayTitle": run.get("displayTitle", ""),
        "mode": m.group(1) if m else None,
        "number": int(m.group(2)) if m else None,
        "status": run.get("status"),
        "event": run.get("event"),
        # When the run last changed. A change to its item after this isn't the run's own.
        "updatedAt": run.get("updatedAt"),
        # A run in its hand-back job has pushed everything it will push.
        "publish_done": any(j["name"] == "publish" and j["status"] == "completed" for j in jobs),
    }


def shape_deploys(runs: list[dict[str, Any]]) -> dict[str, Any]:
    """Staging deploys, newest first: the last one to finish, and whether one is under way."""
    done = [r for r in runs if r.get("status") == "completed"]
    success = next((r for r in done if r.get("conclusion") == "success"), None)
    last = done[0] if done else None
    # A cancelled or skipped deploy says nothing about whether staging works, so it can't
    # hide a failure.
    decisive = next((r for r in done if r.get("conclusion") not in ("cancelled", "skipped")), None)
    keys = ("conclusion", "headSha", "databaseId", "url", "createdAt")
    return {
        "last_success_sha": success["headSha"] if success else None,
        "last_conclusion": last["conclusion"] if last else None,
        "last_decisive_conclusion": decisive["conclusion"] if decisive else None,
        "last": {k: last.get(k) for k in keys} if last else None,
        # The run that decided staging's state, which a deploy-failure bug is about.
        "last_decisive": {k: decisive.get(k) for k in keys} if decisive else None,
        "running": any(r.get("status") == "in_progress" for r in runs),
        "pending": any(r.get("status") not in ("completed", "in_progress") for r in runs),
    }


def snapshot(repo: str, stop_below: int) -> dict[str, Any]:
    owner, name = repo.split("/", 1)
    remaining, reset = rate(gh("api", "rate_limit"))
    snap: dict[str, Any] = {
        "rate_remaining": remaining,
        "rate_reset": reset,
        "prs": [],
        "merged_prs": [],
        # Merged PRs whose follow-ups still need collecting, oldest first.
        "followups_pending": [],
        "issues": [],
        "milestones": [],
        "runs": [],
        # Whether "runs" is every agent run in flight. Only a full read says so.
        "runs_complete": False,
        "recent_runs": [],
        "deploys": shape_deploys([]),
    }
    if remaining < stop_below:
        return snap
    snap["runs_complete"] = True

    ci_runs = gh(
        *("run", "list", "-R", repo, "--workflow", "ci.yml", "--limit", "100"),
        *("--json", "headSha,status,conclusion,event,databaseId,startedAt"),
    )
    pr_pages = graphql(PRS_QUERY, owner, name)
    snap["prs"] = [shape_pr(n, ci_runs) for p in pr_pages for n in p["open"]["nodes"]]
    # The merge commit says whether a deploy has taken the PR yet (verification waits for it).
    snap["merged_prs"] = [
        {
            "number": n["number"],
            "headRefName": n["headRefName"],
            "mergeCommit": (n.get("mergeCommit") or {}).get("oid"),
            "labels": _labels(n),
        }
        for n in pr_pages[0]["merged"]["nodes"]
    ]
    # merged_prs is only the newest 100, and a PR still waiting for its follow-ups can be
    # older than that, so they have a search of their own, whatever their age. Past 100 of
    # them, the rest come up as the catch-up takes labels off.
    pending = gh(
        *("pr", "list", "-R", repo, "--state", "merged", "--label", "followups-pending"),
        *("--limit", "100", "--json", "number"),
    )
    snap["followups_pending"] = sorted(int(p["number"]) for p in pending)
    issue_pages = graphql(ISSUES_QUERY, owner, name)
    snap["issues"] = [shape_issue(n) for p in issue_pages for n in p["issues"]["nodes"]]
    snap["milestones"] = issue_pages[0]["milestones"]["nodes"]

    # Runs still going are listed by status, each status on its own, because a listing of
    # the latest runs drops a long build once enough shorter runs have finished after it.
    # A full page may hide more, and an index that lags the newest runs (checked below)
    # misses them. Either way the count can't be trusted: runs_complete is false, and the
    # orchestrator starts nothing and frees nothing. The jobs aren't read then either, so
    # every run listed counts as still publishing.
    live: list[dict[str, Any]] = []
    seen: set[int] = set()
    for status in LIVE_STATUSES:
        page = gh(
            *("run", "list", "-R", repo, "--workflow", "agent.yml", "--status", status),
            *("--limit", str(RUNS_PAGE), "--json", RUN_FIELDS),
        )
        if len(page) >= RUNS_PAGE:
            snap["runs_complete"] = False
        # A run that moved from queued to in progress between two calls is listed twice.
        live += [r for r in page if r["databaseId"] not in seen]
        seen |= {r["databaseId"] for r in page}
    if not snap["runs_complete"]:
        print(f"snapshot: a page of {RUNS_PAGE} agent runs came back full", file=sys.stderr)
    # When each recent run completed. The orchestrator uses it to tell a run's own hand-back
    # changes from the labels of a run that's starting.
    done_runs = gh(
        *("run", "list", "-R", repo, "--workflow", "agent.yml", "--status", "completed"),
        *("--limit", str(RUNS_PAGE), "--json", RUN_FIELDS),
    )
    # GitHub answers the filtered listings above from a search index, which can lag the
    # runs by half an hour. Then they miss every run started since, and still show runs
    # that have finished as going. The newest runs, unfiltered, are always current, so
    # they correct both. Runs older than that page come from the index alone, which is
    # sound only if the index has caught up to the page: some run in the page is in it.
    newest = gh(
        *("run", "list", "-R", repo, "--workflow", "agent.yml"),
        *("--limit", str(RUNS_PAGE), "--json", RUN_FIELDS),
    )
    indexed = seen | {r["databaseId"] for r in done_runs}
    if len(newest) >= RUNS_PAGE and not indexed & {r["databaseId"] for r in newest}:
        snap["runs_complete"] = False
        print("snapshot: the run index is behind the newest agent runs", file=sys.stderr)
    current = {r["databaseId"]: r for r in newest}
    live = [current.get(r["databaseId"], r) for r in live]
    live = [r for r in live if r["status"] != "completed"]
    live += [r for r in newest if r["status"] != "completed" and r["databaseId"] not in seen]
    done_ids = {r["databaseId"] for r in done_runs}
    done_runs += [
        r for r in newest if r["status"] == "completed" and r["databaseId"] not in done_ids
    ]
    for run in live:
        jobs: list[dict[str, Any]] = []
        if snap["runs_complete"]:
            jobs = gh("run", "view", str(run["databaseId"]), "-R", repo, "--json", "jobs")["jobs"]
        snap["runs"].append(shape_run(run, jobs))
    for run in done_runs:
        if m := TITLE.match(run.get("displayTitle", "")):
            done = {"mode": m.group(1), "number": int(m.group(2))}
            snap["recent_runs"].append({**done, "updatedAt": run.get("updatedAt")})

    # deploy-staging.yml runs only from staging (pushes to it, or dispatched with --ref staging).
    snap["deploys"] = shape_deploys(
        gh(
            *("run", "list", "-R", repo, "--workflow", "deploy-staging.yml"),
            *("--branch", "staging", "--limit", "20"),
            *("--json", "status,conclusion,headSha,databaseId,url,createdAt"),
        )
    )
    return snap


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--stop-below", type=int, default=0)
    args = ap.parse_args()
    print(json.dumps(snapshot(os.environ["GITHUB_REPOSITORY"], args.stop_below)))


if __name__ == "__main__":
    main()
