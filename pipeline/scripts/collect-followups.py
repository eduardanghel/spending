"""Append a merged PR's follow-ups to its milestone's tracker issue.

Follow-ups come from the "Follow-ups" section of the PR description and the
"Follow-ups (non-blocking)" section of the latest independent review. They go on
one tracker issue per milestone as a checklist, and the next milestone's planner
triages them. This never opens an issue per item.

Usage: python3 collect-followups.py PR_NUMBER   (env: GITHUB_REPOSITORY, GH_TOKEN)
"""

import json
import os
import re
import subprocess
import sys

R = os.environ["GITHUB_REPOSITORY"]
HEADING = re.compile(r"^\s*(#{1,6}\s*|\*\*|\d+\.\s*\*\*)?\s*follow-?ups\b", re.IGNORECASE)
ITEM = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+(?:\[[ x]\]\s+)?(.+\S)\s*$")
NONE = re.compile(r"^(none|n/a|nothing)\b", re.IGNORECASE)


def gh(*args: str) -> str:
    cmd = ["gh", *args]  # gh is resolved from PATH on the runner
    return subprocess.run(cmd, check=True, capture_output=True, text=True).stdout.strip()  # noqa: S603


def section_items(text: str) -> list[str]:
    """Bullet items under a Follow-ups heading, up to the next heading."""
    items: list[str] = []
    inside = False
    for line in text.splitlines():
        if HEADING.match(line):
            inside = True
            continue
        if inside and (line.lstrip().startswith("#") or re.match(r"^\s*\*\*[^*]+\*\*\s*$", line)):
            break
        if inside and (m := ITEM.match(line)) and not NONE.match(m.group(1)):
            items.append(m.group(1))
    return items


def main(pr: str) -> None:
    info = json.loads(gh("pr", "view", pr, "-R", R, "--json", "body,headRefName,comments"))
    reviews = [c["body"] for c in info["comments"] if c["body"].startswith("<!-- agent-review -->")]
    found = section_items(info["body"] or "")
    if reviews:
        found += section_items(reviews[-1])
    seen: set[str] = set()
    items: list[str] = []
    for i in found:
        if i.lower() not in seen:
            seen.add(i.lower())
            items.append(i)
    if not items:
        return

    m = re.match(r"^claude/issue-(\d+)$", info["headRefName"])
    milestone = ""
    if m:
        issue = json.loads(gh("issue", "view", m.group(1), "-R", R, "--json", "milestone"))
        milestone = (issue.get("milestone") or {}).get("title", "")
    if not milestone:
        return
    title = f"Follow-ups: {milestone}"
    gh(
        "label",
        "create",
        "tracker",
        "-R",
        R,
        "--color",
        "BFDADC",
        "--description",
        "Follow-up tracker; triaged by the next milestone's planner",
        "--force",
    )
    open_trackers = json.loads(
        gh(
            "issue",
            "list",
            "-R",
            R,
            "--label",
            "tracker",
            "--state",
            "open",
            "--json",
            "number,title,body",
        )
    )
    tracker = next((t for t in open_trackers if t["title"] == title), None)
    lines = "\n".join(f"- [ ] {i} (from #{pr})" for i in items)
    if tracker:
        body = tracker["body"].rstrip() + "\n" + lines
        gh("issue", "edit", str(tracker["number"]), "-R", R, "--body", body)
    else:
        intro = (
            "Non-blocking follow-ups noted on merged PRs in this milestone. The next "
            "milestone's planner triages them: each one is promoted into a chunk, folded "
            "into existing work, or dropped with a reason. Nothing here blocks the milestone."
        )
        gh(
            "issue",
            "create",
            "-R",
            R,
            "--title",
            title,
            "--label",
            "tracker",
            "--milestone",
            milestone,
            "--body",
            f"{intro}\n\n{lines}",
        )
    print(f"collected {len(items)} follow-ups from #{pr}")


if __name__ == "__main__":
    main(sys.argv[1])
