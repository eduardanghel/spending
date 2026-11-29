"""Decide what one of the owner's comments, reviews or new issues asks the pipeline to do.

decide() is pure: an Event goes in, a list of (verb, arg) actions comes out. main() reads the
event JSON from $GITHUB_EVENT_PATH and runs those actions with gh.

Env: GITHUB_REPOSITORY, GH_TOKEN, GITHUB_EVENT_NAME, GITHUB_EVENT_PATH.
"""

import json
import os
import re
import subprocess
from dataclasses import dataclass
from typing import Any, Literal

PRIORITY = re.compile(r"\bpriority\b", re.IGNORECASE)

Action = tuple[str, str]


@dataclass(frozen=True)
class Event:
    kind: Literal["comment", "review", "review_comment", "issue_opened"]
    number: int
    is_pr: bool
    body: str
    labels: frozenset[str]
    state: Literal["open", "closed", "merged"]
    author_is_owner: bool
    url: str
    open_pr: int | None = None
    review_state: str = ""


def decide(ev: Event) -> list[Action]:
    if not ev.author_is_owner:
        return []
    if ev.kind == "issue_opened":
        # He may label it priority as he opens it; any other label means he's handled it.
        if ev.labels - {"priority"}:
            return []
        actions: list[Action] = [("add_label", "ready"), ("add_label", "eddie")]
        if "priority" not in ev.labels and PRIORITY.search(ev.body):
            actions.append(("add_label", "priority"))
        return actions
    # An approval or a bare comment with no text says nothing to act on.
    if ev.kind == "review" and not ev.body.strip() and ev.review_state != "changes_requested":
        return []
    # claude-mention.yml answers these, and the new head gets reviewed anyway. It runs on
    # comments and line comments whose body contains "@claude", but never on reviews.
    if ev.kind in ("comment", "review_comment") and "@claude" in ev.body.lower():
        return []
    # A reply on a task only Eddie can do: an agent reads it against the task's steps.
    if ev.state == "open" and not ev.is_pr and "human-task" in ev.labels:
        return [("add_label", "human-reply")]
    if ev.state == "open":
        if ev.is_pr and "agent-pr" in ev.labels:
            return [("add_label", "eddie"), ("add_label", "eddie-new")]
        if not ev.is_pr and ev.open_pr is not None:
            pr = ev.open_pr
            return [("add_label", f"eddie@{pr}"), ("add_label", f"eddie-new@{pr}")]
    wants_new_work = (
        ev.state == "merged"
        or (not ev.is_pr and ev.state == "closed")
        or (not ev.is_pr and ev.state == "open" and "verifying" in ev.labels)
    )
    if wants_new_work and PRIORITY.search(ev.body):
        return [("create_priority_issue", ev.url)]
    return []


def gh(*args: str) -> str:
    cmd = ["gh", *args]  # gh is resolved from PATH on the runner
    return subprocess.run(cmd, check=True, capture_output=True, text=True).stdout.strip()  # noqa: S603


def _labels(item: dict[str, Any]) -> frozenset[str]:
    return frozenset(label["name"] for label in item.get("labels", []))


def _open_agent_pr(repo: str, issue: int) -> int | None:
    found = json.loads(
        gh(
            *("pr", "list", "-R", repo, "--state", "open", "--label", "agent-pr"),
            *("--head", f"claude/issue-{issue}", "--json", "number"),
        )
    )
    return int(found[0]["number"]) if found else None


def build_event(name: str, payload: dict[str, Any], repo: str) -> Event:
    review_state = ""
    if name == "issue_comment":
        kind: Literal["comment", "review", "review_comment", "issue_opened"] = "comment"
        item, source = payload["issue"], payload["comment"]
        is_pr = "pull_request" in item
        merged = is_pr and bool(item["pull_request"].get("merged_at"))
        state_name = item["state"]
    elif name == "issues":
        kind, is_pr, merged = "issue_opened", False, False
        item = source = payload["issue"]
        state_name = item["state"]
    else:
        kind = "review" if name == "pull_request_review" else "review_comment"
        item, is_pr = payload["pull_request"], True
        source = payload.get("review") or payload["comment"]
        merged = bool(item.get("merged_at"))
        state_name = item["state"]
        review_state = str(source.get("state", "")).lower()
    state: Literal["open", "closed", "merged"] = (
        "merged" if merged else ("open" if state_name == "open" else "closed")
    )
    return Event(
        kind=kind,
        number=int(item["number"]),
        is_pr=is_pr,
        body=source.get("body") or "",
        labels=_labels(item),
        state=state,
        author_is_owner=source.get("author_association") == "OWNER",
        url=source["html_url"],
        open_pr=None if is_pr or state != "open" else _open_agent_pr(repo, int(item["number"])),
        review_state=review_state,
    )


def run(ev: Event, action: Action, repo: str) -> None:
    verb, arg = action
    if verb in ("add_label", "remove_label"):
        label, _, pr = arg.partition("@")
        target = pr or str(ev.number)
        sub = "pr" if pr or ev.is_pr else "issue"
        if label == "human-reply":
            gh("label", "create", label, "-R", repo, "--color", "FBCA04", "--force")
        flag = "--add-label" if verb == "add_label" else "--remove-label"
        gh(sub, "edit", target, "-R", repo, flag, label)
    elif verb == "create_priority_issue":
        first_line = (ev.body.strip().splitlines() or [""])[0][:60]
        gh(
            *("issue", "create", "-R", repo, "--title", f"From Eddie: {first_line}"),
            *("--body", f"{ev.body}\n\n_From {arg}_"),
            *("--label", "ready", "--label", "eddie", "--label", "priority"),
        )
    elif verb == "note":
        print(arg)


def main() -> None:
    repo = os.environ["GITHUB_REPOSITORY"]
    with open(os.environ["GITHUB_EVENT_PATH"]) as f:
        payload = json.load(f)
    ev = build_event(os.environ["GITHUB_EVENT_NAME"], payload, repo)
    for action in decide(ev):
        run(ev, action, repo)


if __name__ == "__main__":
    main()
