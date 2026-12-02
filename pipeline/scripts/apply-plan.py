"""Apply a merged plan's issue set (docs/plans/<milestone>.issues.json) to GitHub.

Idempotent: each issue carries a `<!-- plan-key: KEY -->` marker, so re-running
updates the same issues instead of duplicating them. Existing issues named by
`existing` are rewritten in place. Issues listed in `retire` are closed with
their reason. New human tasks @-mention the owner so they arrive by email.

Usage: python3 apply-plan.py PLAN_JSON   (env: GITHUB_REPOSITORY, OWNER, GH_TOKEN)
"""

import importlib.util
import json
import os
import re
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

R = os.environ["GITHUB_REPOSITORY"]
OWNER = os.environ.get("OWNER", "eduardanghel")
MARKER = re.compile(r"<!-- plan-key: (\S+) -->")


def _sibling(name: str) -> Any:
    # python3 -I leaves this script's directory off sys.path, so load it by path.
    spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name(f"{name}.py"))
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_gh_retry = _sibling("gh_retry")
# Tries again when a call fails for a moment; creating an issue passes retry=False.
gh: Callable[..., str] = _gh_retry.caller("apply-plan")
body_file = _sibling("body_file").body_file


def dep_number(dep: str | int, numbers: dict[str, int], known: dict[str, int]) -> int:
    """The issue number a `depends_on` entry points at.

    A dependency is a key from this file, the plan key of an issue already on GitHub
    (a corrections file lists only the issues it changes), or an issue number.
    """
    d = str(dep)
    if d in numbers:
        return numbers[d]
    if d in known:
        return known[d]
    if d.lstrip("#").isdigit():
        return int(d.lstrip("#"))
    raise ValueError(f"depends_on {d!r} is neither an issue number nor a plan key on any issue")


def ensure_labels() -> None:
    labels = {
        "kind:chunk": "C2E0C6",
        "human-task": "F9D0C4",
        "needs-human": "D93F0B",
        "ready": "0E8A16",
    }
    for name, color in labels.items():
        gh("label", "create", name, "-R", R, "--color", color, "--force")


def main(path: str) -> None:
    with open(path, encoding="utf-8") as f:
        plan = json.load(f)
    milestone = plan["milestone"]
    items = plan["issues"]
    ensure_labels()

    known: dict[str, int] = {}
    listing = gh(
        "issue", "list", "-R", R, "--state", "all", "--limit", "1000", "--json", "number,body"
    )
    for it in json.loads(listing):
        if m := MARKER.search(it.get("body") or ""):
            known[m.group(1)] = it["number"]

    numbers: dict[str, int] = {}
    created_human: list[int] = []
    # Pass 1: make sure every key has an issue number.
    for it in items:
        key = it["key"]
        if it.get("existing"):
            numbers[key] = int(it["existing"])
        elif key in known:
            numbers[key] = known[key]
        else:
            placeholder = f"(being written from the plan)\n\n<!-- plan-key: {key} -->"
            # Not repeated: a create that failed may have landed. A rerun finds it by its key.
            with body_file(placeholder) as path:
                url = gh(
                    *("issue", "create", "-R", R, "--title", it["title"]),
                    *("--milestone", milestone, "--body-file", path),
                    retry=False,
                )
            numbers[key] = int(url.rsplit("/", 1)[1])
            if it.get("human"):
                created_human.append(numbers[key])

    # Pass 2: write titles, bodies, dependencies and labels.
    for it in items:
        key, n = it["key"], numbers[it["key"]]
        deps = [dep_number(d, numbers, known) for d in it.get("depends_on", [])]
        body = it["body"].rstrip()
        if deps:
            body += "\n\nDepends on: " + ", ".join(f"#{d}" for d in deps)
        body += f"\n\n<!-- plan-key: {key} -->"
        with body_file(body) as path:
            args = ["issue", "edit", str(n), "-R", R, "--title", it["title"], "--body-file", path]
            args += ["--milestone", milestone]
            if it.get("human"):
                args += ["--add-label", "human-task", "--add-label", "needs-human"]
                dropped = "ready"
            else:
                args += ["--add-label", "kind:chunk", "--add-label", "ready"]
                dropped = "draft"
            try:
                # gh refuses to remove a label the repo doesn't have, and says so. Any other
                # failure is retried with the removal kept, and fails the run if it lasts.
                gh(*args, "--remove-label", dropped, expected=f"'{re.escape(dropped)}' not found")
            except _gh_retry.GhExpected:
                print(f"#{n}: no {dropped!r} label to remove, so the edit goes without it")
                gh(*args)
        print(f"#{n} {key}: {it['title']}")

    for n in created_human:
        note = (
            f"@{OWNER} New task for you from the {milestone} plan. The steps are above, "
            "and closing this issue unblocks the work that depends on it."
        )
        with body_file(note) as path:
            gh("issue", "comment", str(n), "-R", R, "--body-file", path)

    plan_issue = os.environ.get("PLAN_ISSUE", "")
    for r in plan.get("retire", []):
        num = str(r["issue"])
        if num == plan_issue:
            continue  # the plan issue is closed as completed by the orchestrator
        with body_file(f"Retired by the {milestone} plan: {r['reason']}") as path:
            gh("issue", "comment", num, "-R", R, "--body-file", path)
        gh("issue", "close", num, "-R", R, "--reason", "not planned")
        print(f"#{num} retired")


if __name__ == "__main__":
    main(sys.argv[1])
