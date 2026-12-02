"""Apply a triage run's result to the Follow-ups tracker.

The triage agent decides every unticked tracker item: promoted (part of a new issue it
wrote), covered (already handled), dropped (with a reason) or later (left for a future
triage). This checks the result, creates the new issues, ticks every item that was
promoted, covered or dropped, and comments the decisions on the tracker.

Everything in the result was written by an agent. Titles and bodies go to gh as single
arguments or body files, never through a shell. @-mentions are stripped so a triage issue
can't ping anyone, and HTML comments are defused so a body can't carry a marker the
pipeline reads (such as a plan key). The labels are fixed here, whatever the agent asked
for, and there's no milestone.

After each triage the tracker gets a pipeline marker, `<!-- triage-later: 4,9 at: <epoch> -->`,
with the items still left for later and the time. The orchestrator waits for new items, or
a day, before triaging again, and the brief offers items that aren't `later` first.

Items are numbered by their position among all the tracker's checklist lines, ticked or
not. The tracker is append-only, so the numbers hold while items are appended mid-run.

Each created issue carries a pipeline-written marker per item it covers
(`<!-- triage-item: <tracker>#<n> -->`), added after cleaning, so the agent can't forge one.
A retry after a part-way failure finds them: items that already have an issue are ticked
and get no second one.

Usage: python3 apply-triage.py RESULT_JSON TRACKER_NUMBER RUN_URL
Env: GITHUB_REPOSITORY, GH_TOKEN, and TRIAGE_ITEMS: the unticked numbers the brief gave the
agent, space-separated (empty means none). Only when it's unset are the tracker's unticked
items now used.
"""

import importlib.util
import json
import os
import re
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

R = os.environ["GITHUB_REPOSITORY"]
MAX_ISSUES = 5
DECISIONS = ("promoted", "covered", "dropped", "later")
LABELS = {"follow-up": "C5DEF5", "kind:chunk": "C2E0C6", "ready": "0E8A16"}
# A checklist line. agent-context.sh numbers items with the same pattern in awk, so change
# both together.
CHECKLIST = re.compile(r"^([ \t]*[-*+][ \t]+\[)([ xX])(\][ \t]+)(.*?)[ \t]*$")
DEPENDS = re.compile(r"^\s*depends on", re.IGNORECASE)
# The pipeline's record of the last triage: the items it left for later, and when. The
# orchestrator and agent-context.sh read the newest one, so a triage that leaves everything
# for later isn't started again at once, and newer items are offered first. Agent-written
# text on the tracker has its HTML comments defused, so only the pipeline writes one.
LATER = re.compile(r"<!-- triage-later: ([0-9,]*) at: ([0-9]+) -->")
LATER_LINE = re.compile(r"(?m)^<!-- triage-later: [0-9,]* at: [0-9]+ -->\n?")
# Retries when a write was lost to another writer (a merge appending follow-ups).
RETRIES = 2
RETRY_SLEEP = float(os.environ.get("RETRY_SLEEP", "2"))


def _sibling(name: str) -> Any:
    # python3 -I leaves this script's directory off sys.path, so load it by path.
    spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name(f"{name}.py"))
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


clean: Callable[[str], str] = _sibling("sanitize").clean
# Tries again when a call fails for a moment; creating an issue passes retry=False.
gh: Callable[..., str] = _sibling("gh_retry").caller("apply-triage")
body_file = _sibling("body_file").body_file


def _lines(body: str) -> list[str]:
    # Split on \n alone, as agent-context.sh's awk does, so both number items the same way.
    return body.split("\n")


def unticked(body: str) -> dict[int, str]:
    """The unticked checklist items, by their 1-based position among all checklist lines."""
    found: dict[int, str] = {}
    n = 0
    for line in _lines(body):
        if m := CHECKLIST.match(line.removesuffix("\r")):
            n += 1
            if m.group(2) == " ":
                found[n] = m.group(4)
    return found


def tick(body: str, numbers: set[int]) -> str:
    """The body with those checklist positions ticked, and every other byte left alone."""
    out: list[str] = []
    n = 0
    for line in _lines(body):
        if m := CHECKLIST.match(line.removesuffix("\r")):
            n += 1
            if n in numbers and m.group(2) == " ":
                line = m.group(1) + "x" + line[m.end(1) + 1 :]
        out.append(line)
    return "\n".join(out)


def validate(
    unticked: set[int],
    triage: list[dict[str, Any]],
    issues: list[dict[str, Any]],
    tracker: int | None = None,
) -> list[str]:
    """What's wrong with a triage result, or nothing."""
    errors: list[str] = []
    if len(issues) > MAX_ISSUES:
        errors.append(f"{len(issues)} new issues; a triage run creates at most {MAX_ISSUES}")
    titles = set()
    for i, issue in enumerate(issues, 1):
        title, body = issue.get("title"), issue.get("body")
        if not isinstance(title, str) or not title.strip():
            errors.append(f"new issue {i} has no title")
        elif title.strip() in titles:
            errors.append(f"new issue {i} has the same title as another")
        else:
            titles.add(title.strip())
        if not isinstance(body, str) or not body.strip():
            errors.append(f"new issue {i} has no body")
        elif tracker is not None and any(
            DEPENDS.match(ln) and str(tracker) in re.findall(r"#(\d+)", ln)
            for ln in body.splitlines()
        ):
            # The tracker never closes, so the issue would never start.
            errors.append(f"new issue {i} depends on the tracker #{tracker}")
    seen: list[int] = []
    for t in triage:
        n, decision = t.get("item"), t.get("decision")
        if not isinstance(n, int) or isinstance(n, bool):
            errors.append(f"item {n!r} isn't a number")
            continue
        seen.append(n)
        if n not in unticked:
            errors.append(f"item {n} isn't one of the unticked items")
        if decision not in DECISIONS:
            errors.append(f"item {n}: decision {decision!r} isn't one of {', '.join(DECISIONS)}")
        where = t.get("where")
        if decision == "promoted" and (not isinstance(where, str) or where.strip() not in titles):
            errors.append(f"item {n} is promoted, but its 'where' names none of the new issues")
    wheres = {
        t["where"].strip()
        for t in triage
        if t.get("decision") == "promoted" and isinstance(t.get("where"), str)
    }
    for title in sorted(titles - wheres):
        errors.append(f"new issue {title!r} has no promoted item")
    twice = sorted({n for n in seen if seen.count(n) > 1})
    if twice:
        errors.append(f"items decided more than once: {', '.join(map(str, twice))}")
    missing = sorted(unticked - set(seen))
    if missing:
        errors.append(f"items with no decision: {', '.join(map(str, missing))}")
    return errors


def _tracker_body(tracker: str) -> str:
    return str(json.loads(gh("issue", "view", tracker, "-R", R, "--json", "body"))["body"] or "")


def _cell(text: str) -> str:
    return clean(" ".join(text.split())).replace("|", "\\|")


def _marker(tracker: str, n: int) -> str:
    return f"<!-- triage-item: {tracker}#{n} -->"


def _existing(tracker: str) -> dict[int, int]:
    """Items that already have a follow-up issue, open or closed, from their markers."""
    listing = gh(
        *("issue", "list", "-R", R, "--label", "follow-up", "--state", "all"),
        *("--limit", "1000", "--json", "number,body"),
    )
    found: dict[int, int] = {}
    pattern = re.compile(rf"<!-- triage-item: {re.escape(tracker)}#(\d+) -->")
    for issue in json.loads(listing or "[]"):
        for n in pattern.findall(issue.get("body") or ""):
            found.setdefault(int(n), int(issue["number"]))
    return found


def later_marker(body: str) -> tuple[set[int], int | None]:
    """The items the newest triage left for later, and when it ran (epoch seconds)."""
    found = LATER.findall(body)
    if not found:
        return set(), None
    items, at = found[-1]
    return {int(n) for n in items.split(",") if n}, int(at)


def with_marker(body: str, later: set[int], at: int) -> str:
    """The body with one triage-later marker, at the end, in place of any older ones."""
    base = LATER_LINE.sub("", body)
    if base and not base.endswith("\n"):
        base += "\n"
    return base + f"<!-- triage-later: {','.join(map(str, sorted(later)))} at: {at} -->\n"


def _tick_tracker(
    tracker: str, numbers: set[int], later: Callable[[str], set[int]] | None = None, at: int = 0
) -> None:
    """Tick those items, then read back to check the write held, and write again if not.

    With `later`, the triage-later marker is rewritten in the same write, from the body as
    it is then. A merge may append follow-ups at the same moment, and the later write wins.
    Both changes are idempotent, so a lost write is simply made again.
    """
    for attempt in range(RETRIES + 2):
        body = _tracker_body(tracker)
        ticked = tick(body, numbers)
        if later is not None:
            ticked = with_marker(ticked, later(ticked), at)
        if ticked == body:
            return
        if attempt > RETRIES:
            raise SystemExit(f"the tracker #{tracker} lost its ticks again")
        if attempt:
            time.sleep(RETRY_SLEEP)
        with body_file(ticked) as path:
            gh("issue", "edit", tracker, "-R", R, "--body-file", path)


def main(result_path: str, tracker: str, run_url: str) -> int:
    with open(result_path, encoding="utf-8") as f:
        result = json.load(f)
    triage = result.get("triage") or []
    issues = result.get("followups") or []
    items = unticked(_tracker_body(tracker))
    given = os.environ.get("TRIAGE_ITEMS")
    numbers = set(items) if given is None else {int(n) for n in given.split() if n.isdigit()}

    errors = validate(numbers, triage, issues, int(tracker))
    if errors:
        note = f"Triage result rejected, so nothing was changed · [run]({run_url})\n\n"
        note += "\n".join(f"- {clean(e)}" for e in errors)
        with body_file(note) as path:
            gh("issue", "comment", tracker, "-R", R, "--body-file", path)
        print("\n".join(errors), file=sys.stderr)
        return 1

    # A retry after a part-way failure: items that already have an issue are done, so
    # they're ticked first and get no second issue.
    existing = _existing(tracker)
    if set(existing) & set(items):
        _tick_tracker(tracker, set(existing))

    for name, color in LABELS.items():
        gh("label", "create", name, "-R", R, "--color", color, "--force")
    created: dict[str, int] = {}
    for issue in issues:
        key = issue["title"].strip()
        covers = sorted(
            int(t["item"])
            for t in triage
            if t["decision"] == "promoted" and t["where"].strip() == key
        )
        if all(n in existing for n in covers):
            created[key] = existing[covers[0]]
            continue
        body = clean(issue["body"].rstrip())
        body += f"\n\n_Triaged from the Follow-ups tracker #{tracker} ([run]({run_url}))._\n"
        body += "\n".join(_marker(tracker, n) for n in covers)
        labels = [arg for label in LABELS for arg in ("--label", label)]
        # Not repeated: a create that failed may have landed. A rerun finds it by its markers.
        with body_file(body) as path:
            url = gh(
                *("issue", "create", "-R", R, "--title", clean(key), "--body-file", path),
                *labels,
                retry=False,
            )
        created[key] = int(url.rsplit("/", 1)[1])

    # Read again just before writing: a merge may have appended items during the run. Items
    # an earlier triage left for later and this one didn't decide stay later.
    decided = {t["item"] for t in triage}
    now_later = {t["item"] for t in triage if t["decision"] == "later"}

    def later(body: str) -> set[int]:
        still = set(unticked(body))
        return ((later_marker(body)[0] - decided) | now_later) & still

    done = {t["item"] for t in triage if t["decision"] != "later"} | set(existing)
    _tick_tracker(tracker, done, later, int(time.time()))

    rows = ["| # | Follow-up | Decision | Where / why |", "| --- | --- | --- | --- |"]
    for t in sorted(triage, key=lambda t: int(t["item"])):
        where = str(t.get("where") or "").strip()
        if t["decision"] == "promoted":
            where = f"#{created[where]}"
        why = " · ".join(x for x in (where, str(t.get("reason") or "")) if x)
        rows.append(
            f"| {t['item']} | {_cell(items.get(t['item'], ''))} | {t['decision']} | {_cell(why)} |"
        )
    note = f"Triaged · [run]({run_url})\n\n" + "\n".join(rows)
    with body_file(note) as path:
        gh("issue", "comment", tracker, "-R", R, "--body-file", path)
    for title, n in created.items():
        print(f"#{n} {clean(title)}")
    return 0


if __name__ == "__main__":
    sys.exit(main(*sys.argv[1:4]))
