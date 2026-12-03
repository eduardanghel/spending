"""Append a merged PR's follow-ups to the one rolling tracker issue.

Follow-ups come from the "Follow-ups" section of the PR description and the
"Follow-ups (non-blocking)" section of the latest independent review. They go on one
open issue titled "Follow-ups" with the label `tracker`, whatever the milestone, as a
checklist. A triage run turns them into issues. This never opens an issue per item.

Triage addresses items by number, so each appended item is stamped with its number (see
tracker.py), and existing lines are never reordered. The tracker is rewritten whole on
every merge, so once its body passes tracker.THRESHOLD, the ticked lines move to closed
archive issues (label `tracker-archive`) and the live body keeps only what's left. Every
remaining line is stamped first, so no item's number changes. This is checked on every
merge, with new follow-ups or without. If the body is still past tracker.WARN after that,
it prints a warning. Each merge also stamps a line typed in by hand since, at the number
it already has (tracker.stamp_unstamped).

A run that dies part-way through a rotation loses nothing. A ticked line leaves the
tracker only in the write that follows its archive, and a retry finds the archives by
their `<!-- tracker-archive-of: N -->` marker and makes new ones only for lines that no
archive holds yet.

Usage: python3 collect-followups.py PR_NUMBER   (env: GITHUB_REPOSITORY, GH_TOKEN)
With DRY_RUN=true it reads and writes nothing, as in the orchestrator's dry runs.
"""

import importlib.util
import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Any

R = os.environ["GITHUB_REPOSITORY"]
# Retries when a write was lost to another writer (a triage run ticking items).
RETRIES = 2
RETRY_SLEEP = float(os.environ.get("RETRY_SLEEP", "2"))
HEADING = re.compile(r"^\s*(#{1,6}\s*|\*\*|\d+\.\s*\*\*)?\s*follow-?ups\b", re.IGNORECASE)
ITEM = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+(?:\[[ x]\]\s+)?(.+\S)\s*$")
NONE = re.compile(r"^(none|n/a|nothing)\b", re.IGNORECASE)
SOURCE = re.compile(r"\s*\(from #\d+\)\s*$")
TITLE = "Follow-ups"
ARCHIVE_LABEL = "tracker-archive"
# Who writes the archives: the orchestrator runs this with the workflow's GITHUB_TOKEN, and
# gh lists issues that token made as by this app. No person's login can hold a "/".
BOT_LOGIN = "app/github-actions"
INTRO = (
    "Non-blocking follow-ups from merged PRs. While fewer follow-up issues are waiting or "
    "being built than there are ordinary run slots, a triage run turns more of them into issues."
)


def _sibling(name: str) -> Any:
    # python3 -I leaves this script's directory off sys.path, so load it by path.
    spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name(f"{name}.py"))
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


clean = _sibling("sanitize").clean
body_file = _sibling("body_file").body_file
tracker_items = _sibling("tracker")
# This runs once, straight after a merge, so a passing API error (a 502, a timeout) would
# lose the PR's follow-ups for good. Every call here is safe to repeat except creating the
# tracker, which passes retry=False so a retry can't open a second one.
_gh_retry = _sibling("gh_retry")
gh = _gh_retry.caller("collect-followups")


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
    """The tracker body with each new item appended as an unticked, stamped line.

    An item is new unless the tracker's live body already has it, ticked or not. One that
    was ticked and archived can come back, and triage can call it covered. Existing lines
    are left exactly as they are. Agents wrote the items, so each is cleaned: no
    mentions, and no HTML comments that could carry a marker (or forge a stamp).
    """
    seen = {_key(it.text) for it in tracker_items.items(body)}
    number = tracker_items.next_number(body)
    lines: list[str] = []
    for item in map(clean, items):
        key = _key(item)
        if key and key not in seen:
            seen.add(key)
            text = f"{SOURCE.sub('', item).strip()} (from #{pr})"
            lines.append(f"- [ ] {text} {tracker_items.stamp(number)}")
            number += 1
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


def _label() -> None:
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


def archive(tracker: int, lines: list[str]) -> None:
    """Make sure every one of those ticked lines is in a closed archive issue.

    Lines an archive of this tracker already holds (from a run that died part-way) aren't
    archived again, and an archive such a run left open is closed. Only the pipeline's own
    archives count: anyone who can label issues could otherwise label one that claims to
    hold lines, and they'd leave the tracker without ever being archived.
    """
    # The listing comes newest first, and a retry needs only the archives made by the run
    # that died, whose lines are still on the tracker; older archives' lines left it long
    # ago. So the limit could bite only if one rotation made over 1000 archives, which a
    # tracker kept near THRESHOLD bytes can't.
    listing = gh(
        *("issue", "list", "-R", R, "--label", ARCHIVE_LABEL, "--state", "all"),
        *("--limit", "1000", "--json", "number,state,body,author"),
    )
    held: set[int] = set()
    for issue in json.loads(listing or "[]"):
        text = issue.get("body") or ""
        author = issue.get("author") or {}
        ours = author.get("is_bot") is True and author.get("login") == BOT_LOGIN
        if not ours or tracker_items.archive_of(text) != tracker:
            continue
        held |= {it.number for it in tracker_items.items(text)}
        if issue.get("state") == "OPEN":
            gh("issue", "close", str(issue["number"]), "-R", R, "--reason", "completed")
    todo = [ln for ln in lines if tracker_items.items(ln)[0].number not in held]
    if not todo:
        return
    gh(
        *("label", "create", ARCHIVE_LABEL, "-R", R, "--color", "EDEDED"),
        *("--description", "Ticked follow-ups moved out of the tracker", "--force"),
    )
    for text in tracker_items.archive_bodies(tracker, todo):
        numbers = [it.number for it in tracker_items.items(text)]
        title = f"Follow-ups archive: items {numbers[0]}-{numbers[-1]}"
        # Not repeated: a create that failed may have landed. A rerun finds it by its marker.
        with body_file(text) as path:
            url = gh(
                *("issue", "create", "-R", R, "--title", title),
                *("--label", ARCHIVE_LABEL, "--body-file", path),
                retry=False,
            )
        number = url.rstrip("/").rsplit("/", 1)[-1]
        gh("issue", "close", number, "-R", R, "--reason", "completed")
        print(f"archived {len(numbers)} ticked follow-ups from #{tracker} in #{number}")


def main(pr: str) -> None:
    if os.environ.get("DRY_RUN") == "true":
        return
    info = json.loads(gh("pr", "view", pr, "-R", R, "--json", "body,comments"))
    reviews = [c["body"] for c in info["comments"] if c["body"].startswith("<!-- agent-review -->")]
    items = section_items(info["body"] or "")
    if reviews:
        items += section_items(reviews[-1])
    if items:
        _label()
    # Read just before writing, then read again to check the write held: a triage run in
    # another job may tick items at the same moment, and the later write wins. Appending and
    # rotating are idempotent, so a lost write is simply made again. If archiving fails,
    # the new items still go in, on the whole body, and the run fails afterwards.
    unarchived: SystemExit | None = None
    final = ""
    for attempt in range(RETRIES + 2):
        tracker = _tracker()
        if tracker is None:
            if not items:
                return
            body = append_items(INTRO + "\n", items, int(pr))
            with body_file(body) as path:
                gh(
                    *("issue", "create", "-R", R, "--title", TITLE),
                    *("--label", "tracker", "--body-file", path),
                    retry=False,
                )
            break
        old = tracker["body"] or ""
        # A line typed in by hand is stamped before this merge's stamps could move it.
        body = append_items(tracker_items.stamp_unstamped(old), items, int(pr))
        if unarchived is None and tracker_items.needs_rotation(body):
            live, ticked = tracker_items.rotate(body)
            if ticked:
                try:
                    archive(int(tracker["number"]), ticked)
                    body = live
                except _gh_retry.GhFailed as e:
                    unarchived = e
        final = body
        if body == old:
            break
        if attempt > RETRIES:
            sys.exit(f"the tracker #{tracker['number']} lost the follow-ups from #{pr} again")
        if attempt:
            time.sleep(RETRY_SLEEP)
        with body_file(body) as path:
            gh("issue", "edit", str(tracker["number"]), "-R", R, "--body-file", path)
    if items:
        print(f"collected follow-ups from #{pr}")
    if tracker is not None and unarchived is None and tracker_items.too_big(final):
        # Shown on the run, and the daily summary says it too (digest-facts.sh). A failed
        # archive isn't this: the run fails, and its pipeline bug says why.
        print(
            f"::warning::the Follow-ups tracker #{tracker['number']} is "
            f"{len(final.encode()):,} bytes, past the {tracker_items.WARN:,} warning level, and "
            "rotating can't shrink it. GitHub caps an issue body at 65,536 characters, so "
            "triage the backlog down before merges stop writing to it."
        )
    if unarchived is not None:
        sys.exit(f"couldn't archive the tracker's ticked follow-ups: {unarchived}")


if __name__ == "__main__":
    main(sys.argv[1])
