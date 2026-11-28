"""Hold other agent work while Eddie's priority issue lands, and release it afterwards.

A priority issue is Eddie's correction. While one is open and not yet merged, every other
open agent PR and every partial build is labelled `held`, so nothing lands in the old
direction. When none is active any more, everything held is released. If a priority PR
merged after something was held, that thing is released with `correction`, and a PR also
gets a failed `agent-review`, so its next step is a fix round that brings it in line.

plan_hold() is pure: a HoldState goes in, a list of (verb, target, arg) actions comes out.
Targets are "pr/N" or "issue/N". main() gathers the state with gh and runs the actions,
or only prints them when DRY_RUN=true.

It writes the numbers of the priority issues holding the pipeline, space-separated, to
$HOLD_ACTIVE_FILE when that is set, so step 7 starts nothing else while they're open. It
writes the merged corrections still to apply, one "issue pr" per line, to
$HOLD_CORRECTIONS_FILE when that is set, for the orchestrator's corrections step.

Env: GITHUB_REPOSITORY, GH_TOKEN, DRY_RUN, HOLD_ACTIVE_FILE, HOLD_CORRECTIONS_FILE.
"""

import json
import os
import re
import subprocess
from dataclasses import dataclass, field
from typing import Any, Literal

Action = tuple[str, str, str]
PrState = Literal["none", "open", "merged", "closed"]
BRANCH = re.compile(r"^claude/issue-(\d+)$")
CORRECTIONS = re.compile(r"^docs/plans/corrections/.*\.issues\.json$")


@dataclass(frozen=True)
class PriorityIssue:
    number: int
    labels: frozenset[str]
    pr_state: PrState  # its agent PRs: merged wins over open, open over closed
    merged_at: str | None = None
    open: bool = True
    # The merged PR, when it carries a corrections file that hasn't been applied yet.
    unapplied_pr: int | None = None


@dataclass(frozen=True)
class Pr:
    number: int
    labels: frozenset[str]  # includes deploy-failure and pipeline when its issue has them
    issue: int | None
    held_at: str | None = None  # when `held` was last added


@dataclass(frozen=True)
class HeldIssue:
    number: int
    held_at: str | None


@dataclass(frozen=True)
class HoldState:
    priority: list[PriorityIssue]
    prs: list[Pr]  # open agent PRs
    partial: list[int]  # open issues with a pushed branch, no open or merged PR, not running
    held_issues: list[HeldIssue] = field(default_factory=list)


UNSTARTABLE = frozenset({"hold", "human-task", "draft"})
# Fixes that are never held: a broken staging deploy, and a bug in the pipeline itself.
NEVER_HELD = frozenset({"deploy-failure", "pipeline"})


def _active(p: PriorityIssue) -> bool:
    # needs-human doesn't end the hold: Eddie is already involved. verifying with no PR is
    # a build that found nothing to change, and a merged one is done. One that hasn't
    # started must be able to start, or it would hold everything forever.
    if not p.open or "priority" not in p.labels or "verifying" in p.labels:
        return False
    if p.pr_state == "none":
        return "ready" in p.labels and not p.labels & UNSTARTABLE
    return p.pr_state == "open"


def _stuck(p: PriorityIssue) -> bool:
    # Merged, but its corrections file isn't applied yet, or it's waiting on Eddie: what's
    # held stays held until that's done, but nothing new is held.
    return (
        p.open
        and "priority" in p.labels
        and p.pr_state == "merged"
        and ("needs-human" in p.labels or p.unapplied_pr is not None)
    )


def pending_corrections(state: HoldState) -> list[tuple[int, int]]:
    """(issue, merged PR) pairs whose corrections file the orchestrator should apply now."""
    return [
        (p.number, p.unapplied_pr)
        for p in state.priority
        if p.open
        and "priority" in p.labels
        and p.unapplied_pr is not None
        and not p.labels & {"needs-human", "hold"}
    ]


def holding(state: HoldState) -> list[int]:
    """Priority issues holding the pipeline: while any do, only they and deploy fixes start."""
    return sorted(p.number for p in state.priority if _active(p) or _stuck(p))


def _refs(numbers: list[int]) -> str:
    return " and ".join(f"#{n}" for n in numbers)


def _release(target: str, held_at: str | None, priority: list[PriorityIssue]) -> list[Action]:
    # No label time found: assume it was held before the merge. A needless fix round costs
    # little; merging work that ignores the correction costs a lot.
    merged = sorted(
        (p for p in priority if p.merged_at and (held_at is None or p.merged_at > held_at)),
        key=lambda p: (p.merged_at or "", p.number),
    )
    actions: list[Action] = []
    if merged:
        refs = _refs([p.number for p in merged])
        many = len(merged) > 1
        actions.append(("add_label", target, "correction"))
        if target.startswith("pr/"):
            word = "corrections" if many else "correction"
            actions.append(
                ("set_review_failure", target, f"Bring in line with Eddie's {word} {refs}")
            )
            # After the steps that can fail, so a pass that keeps failing doesn't repeat it.
            text = (
                f"{refs} (Eddie's correction{'s' if many else ''}) "
                f"{'have' if many else 'has'} merged. "
                f"Bring this PR in line with {'them' if many else 'it'}."
            )
            actions.append(("comment", target, text))
    # Last, so a pass that dies halfway leaves it held rather than released uncorrected.
    actions.append(("remove_label", target, "held"))
    return actions


def plan_hold(state: HoldState) -> list[Action]:
    active = sorted(p.number for p in state.priority if _active(p))
    held_issues = {h.number for h in state.held_issues}
    actions: list[Action] = []
    if active:
        for pr in state.prs:
            exempt = pr.issue in active or bool(pr.labels & NEVER_HELD)
            held = "held" in pr.labels
            if exempt and held:
                actions.append(("remove_label", f"pr/{pr.number}", "held"))
            elif not exempt and not held:
                actions.append(("add_label", f"pr/{pr.number}", "held"))
                actions.append(
                    ("comment", f"pr/{pr.number}", f"Held for #{active[0]}, Eddie's correction")
                )
        for n in state.partial:
            if n not in held_issues and n not in active:
                actions.append(("add_label", f"issue/{n}", "held"))
        return actions
    if any(_stuck(p) for p in state.priority):
        return []
    for pr in state.prs:
        if "held" in pr.labels:
            actions += _release(f"pr/{pr.number}", pr.held_at, state.priority)
    for h in state.held_issues:
        actions += _release(f"issue/{h.number}", h.held_at, state.priority)
    return actions


def gh(*args: str) -> str:
    cmd = ["gh", *args]  # gh is resolved from PATH on the runner
    return subprocess.run(cmd, check=True, capture_output=True, text=True).stdout.strip()  # noqa: S603


def _labels(item: dict[str, Any]) -> frozenset[str]:
    return frozenset(label["name"] for label in item.get("labels", []))


def _held_at(repo: str, number: int) -> str | None:
    events = gh(
        *("api", f"repos/{repo}/issues/{number}/timeline", "--paginate"),
        *("--jq", '.[] | select(.event == "labeled" and .label.name == "held") | .created_at'),
    )
    lines = events.splitlines()
    return lines[-1] if lines else None


def _issue_of(branch: str) -> int | None:
    m = BRANCH.match(branch)
    return int(m.group(1)) if m else None


def _unapplied(repo: str, issue: int, pr: int) -> bool:
    """Whether PR carries a corrections file that the orchestrator hasn't applied yet."""
    files = gh("pr", "view", str(pr), "-R", repo, "--json", "files", "--jq", ".files[].path")
    if not any(CORRECTIONS.match(f) for f in files.splitlines()):
        return False
    bodies = gh("api", f"repos/{repo}/issues/{issue}/comments", "--paginate", "--jq", ".[].body")
    return f"<!-- corrections-applied: {pr} -->" not in bodies


def gather(repo: str) -> HoldState:
    prs = json.loads(
        gh(
            *("pr", "list", "-R", repo, "--label", "agent-pr", "--state", "all"),
            *("--limit", "300", "--json", "number,headRefName,state,mergedAt,labels"),
        )
    )
    by_issue: dict[int, list[dict[str, Any]]] = {}
    for p in prs:
        if (n := _issue_of(p["headRefName"])) is not None:
            by_issue.setdefault(n, []).append(p)

    def pr_state(n: int) -> tuple[PrState, str | None, int | None]:
        states = [p["state"] for p in by_issue.get(n, [])]
        merged = [p for p in by_issue.get(n, []) if p["state"] == "MERGED"]
        if merged:
            last = max(merged, key=lambda p: str(p["mergedAt"]))
            return "merged", last["mergedAt"], int(last["number"])
        if "OPEN" in states:
            return "open", None, None
        return ("closed" if states else "none"), None, None

    priority = []
    listed = gh(
        *("issue", "list", "-R", repo, "--label", "priority", "--state", "all"),
        *("--limit", "50", "--json", "number,labels,state"),
    )
    for it in json.loads(listed):
        st, merged_at, merged_pr = pr_state(int(it["number"]))
        is_open = it["state"] == "OPEN"
        priority.append(
            PriorityIssue(
                number=int(it["number"]),
                labels=_labels(it),
                pr_state=st,
                merged_at=merged_at,
                open=is_open,
                unapplied_pr=(
                    merged_pr
                    if is_open
                    and merged_pr is not None
                    and _unapplied(repo, int(it["number"]), merged_pr)
                    else None
                ),
            )
        )

    issues = json.loads(
        gh(
            "issue",
            "list",
            "-R",
            repo,
            "--state",
            "open",
            "--limit",
            "500",
            "--json",
            "number,labels",
        )
    )
    issue_labels = {int(it["number"]): _labels(it) for it in issues}

    open_prs = []
    for p in prs:
        if p["state"] != "OPEN":
            continue
        n = _issue_of(p["headRefName"])
        labels = _labels(p)
        if n is not None:
            labels |= issue_labels.get(n, frozenset()) & NEVER_HELD
        held_at = _held_at(repo, int(p["number"])) if "held" in labels else None
        open_prs.append(Pr(number=int(p["number"]), labels=labels, issue=n, held_at=held_at))

    branches = gh("api", f"repos/{repo}/branches", "--paginate", "--jq", ".[].name").splitlines()
    partial = []
    for b in branches:
        n = _issue_of(b)
        if n is None or n not in issue_labels:
            continue
        if issue_labels[n] & ({"in-progress", "priority"} | NEVER_HELD):
            continue
        if any(p["state"] in ("OPEN", "MERGED") for p in by_issue.get(n, [])):
            continue
        partial.append(n)

    held_issues = [
        HeldIssue(number=n, held_at=_held_at(repo, n))
        for n, labels in sorted(issue_labels.items())
        if "held" in labels
    ]
    return HoldState(
        priority=priority, prs=open_prs, partial=sorted(partial), held_issues=held_issues
    )


COLOURS = {"held": "C5DEF5", "correction": "B60205"}


def run(action: Action, repo: str) -> None:
    verb, target, arg = action
    kind, _, number = target.partition("/")
    if verb in ("add_label", "remove_label"):
        if verb == "add_label" and arg in COLOURS:
            gh("label", "create", arg, "-R", repo, "--color", COLOURS[arg], "--force")
        flag = "--add-label" if verb == "add_label" else "--remove-label"
        gh(kind, "edit", number, "-R", repo, flag, arg)
    elif verb == "comment":
        gh(kind, "comment", number, "-R", repo, "--body", arg)
    elif verb == "set_review_failure":
        sha = gh("pr", "view", number, "-R", repo, "--json", "headRefOid", "--jq", ".headRefOid")
        gh(
            *("api", f"repos/{repo}/statuses/{sha}", "-f", "state=failure"),
            *("-f", "context=agent-review", "-f", f"description={arg}", "--silent"),
        )
    else:
        raise ValueError(f"unknown action {verb}")


def main() -> None:
    repo = os.environ["GITHUB_REPOSITORY"]
    dry = os.environ.get("DRY_RUN", "false") == "true"
    state = gather(repo)
    if out := os.environ.get("HOLD_ACTIVE_FILE"):
        with open(out, "w", encoding="utf-8") as f:
            f.write(" ".join(str(n) for n in holding(state)))
    if out := os.environ.get("HOLD_CORRECTIONS_FILE"):
        with open(out, "w", encoding="utf-8") as f:
            f.write("".join(f"{n} {pr}\n" for n, pr in pending_corrections(state)))
    for action in plan_hold(state):
        print(f"orchestrator: → hold: {' '.join(action)}")
        if not dry:
            run(action, repo)


if __name__ == "__main__":
    main()
