"""Append a merged PR's follow-ups to the one rolling tracker issue.

Follow-ups come from the "Follow-ups" section of the PR description and the
"Follow-ups (non-blocking)" section of the latest independent review. They go on one
open issue titled "Follow-ups" with the label `tracker`, whatever the milestone, as a
checklist. A triage run turns them into issues. This never opens an issue per item.

The tracker is append-only: triage addresses items by their position among the
checklist lines, so lines are never removed or reordered here.

Usage: python3 collect-followups.py PR_NUMBER   (env: GITHUB_REPOSITORY, GH_TOKEN)
"""

import importlib.util
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

R = os.environ["GITHUB_REPOSITORY"]
# Retries when a write was lost to another writer (a triage run ticking items).
RETRIES = 2
RETRY_SLEEP = float(os.environ.get("RETRY_SLEEP", "2"))
# Tries for one gh call that fails outright (a 502 or a timeout from the API).
GH_TRIES = 4
HEADING = re.compile(r"^\s*(#{1,6}\s*|\*\*|\d+\.\s*\*\*)?\s*follow-?ups\b", re.IGNORECASE)
ITEM = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+(?:\[[ x]\]\s+)?(.+\S)\s*$")
NONE = re.compile(r"^(none|n/a|nothing)\b", re.IGNORECASE)
CHECKLIST = re.compile(r"^\s*[-*+]\s+\[[ xX]\]\s+(.*?)\s*$")
SOURCE = re.compile(r"\s*\(from #\d+\)\s*$")
TITLE = "Follow-ups"
INTRO = (
    "Non-blocking follow-ups from merged PRs. When no follow-up issue is being built, "
    "a triage run turns them into issues."
)


def _sanitize() -> Any:
    # python3 -I leaves this script's directory off sys.path, so load it by path.
    spec = importlib.util.spec_from_file_location(
        "sanitize", Path(__file__).with_name("sanitize.py")
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


clean = _sanitize().clean


def gh(*args: str, retry: bool = True) -> str:
    """gh's output, trying again when a call fails for a moment.

    This runs once, straight after a merge, so a passing API error (a 502, a timeout)
    would lose the PR's follow-ups for good. Every call here is safe to repeat except
    creating the tracker, which passes retry=False so a retry can't open a second one.
    When gh keeps failing, its own message is what gets reported.
    """
    cmd = ["gh", *args]  # gh is resolved from PATH on the runner
    tries = GH_TRIES if retry else 1
    for attempt in range(tries):
        if attempt:
            time.sleep(RETRY_SLEEP * attempt)
        try:
            return subprocess.run(cmd, check=True, capture_output=True, text=True).stdout.strip()  # noqa: S603
        except subprocess.CalledProcessError as e:
            # Not the whole command: an edit carries the tracker's body.
            error = f"gh {' '.join(args[:2])} failed: {(e.stderr or '').strip()}"
            print(f"collect-followups: {error}", file=sys.stderr)
    sys.exit(f"collect-followups: {error}")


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


def _key(text: str) -> str:
    """An item as compared for repeats: no source suffix, lowercased, spaces collapsed."""
    return " ".join(SOURCE.sub("", text).lower().split())


def append_items(body: str, items: list[str], pr: int) -> str:
    """The tracker body with each new item appended as an unticked line.

    An item is new unless the tracker already has it, ticked or not. Existing lines are
    left exactly as they are, so item numbers stay stable. Agents wrote the items, so each
    is cleaned: no mentions, and no HTML comments that could carry a marker.
    """
    seen = {_key(m.group(1)) for ln in body.splitlines() if (m := CHECKLIST.match(ln))}
    lines: list[str] = []
    for item in map(clean, items):
        key = _key(item)
        if key and key not in seen:
            seen.add(key)
            lines.append(f"- [ ] {SOURCE.sub('', item).strip()} (from #{pr})")
    if not lines:
        return body
    return body.rstrip() + "\n" + "\n".join(lines) + "\n"


def _tracker() -> dict[str, Any] | None:
    """The open issue titled exactly "Follow-ups" with the label tracker, if there is one."""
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
    found = [t for t in open_trackers if t["title"] == TITLE]
    return min(found, key=lambda t: int(t["number"])) if found else None


def main(pr: str) -> None:
    info = json.loads(gh("pr", "view", pr, "-R", R, "--json", "body,comments"))
    reviews = [c["body"] for c in info["comments"] if c["body"].startswith("<!-- agent-review -->")]
    items = section_items(info["body"] or "")
    if reviews:
        items += section_items(reviews[-1])
    if not items:
        return

    gh(
        "label",
        "create",
        "tracker",
        "-R",
        R,
        "--color",
        "BFDADC",
        "--description",
        "The rolling follow-up list; a triage run turns it into issues",
        "--force",
    )
    # Read just before writing, then read again to check the write held: a triage run in
    # another job may tick items at the same moment, and the later write wins. Appending is
    # idempotent, so a lost append is simply made again.
    for attempt in range(RETRIES + 2):
        tracker = _tracker()
        if tracker is None:
            body = append_items(INTRO + "\n", items, int(pr))
            gh(
                "issue",
                "create",
                "-R",
                R,
                "--title",
                TITLE,
                "--label",
                "tracker",
                "--body",
                body,
                retry=False,
            )
            break
        old = tracker["body"] or ""
        body = append_items(old, items, int(pr))
        if body == old:
            break
        if attempt > RETRIES:
            sys.exit(f"the tracker #{tracker['number']} lost the follow-ups from #{pr} again")
        if attempt:
            time.sleep(RETRY_SLEEP)
        gh("issue", "edit", str(tracker["number"]), "-R", R, "--body", body)
    print(f"collected follow-ups from #{pr}")


if __name__ == "__main__":
    main(sys.argv[1])
