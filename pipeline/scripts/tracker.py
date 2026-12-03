"""The Follow-ups tracker's items: how they're numbered, and how ticked ones are archived.

Triage addresses tracker items by number, so a number must never change or be reused. A
checklist line can end with a pipeline-written stamp, `<!-- item: N -->`, which gives its
number. A line without one is numbered one past the line before it, so a tracker with no
stamps is numbered by position, as it always was. collect-followups.py stamps each item it
appends, with a number past the highest ever given.

The tracker body is rewritten on every merge, and GitHub caps an issue body, so it can't
grow forever. Once it passes THRESHOLD bytes, and its ticked lines add up to ROTATE_MIN,
they move to closed archive issues, ARCHIVE_MAX bytes at most each. Every line left behind
is stamped first, so its number survives the lines above it going. The live body keeps a marker,
`<!-- tracker-last-item: N -->`, with the highest number given, so an archived item's
number is never handed out again. A body still past WARN after that can't shrink by
rotating, so collect-followups.py and the daily summary warn about it.

A line added by hand after a rotation has no stamp. Going by the line above, it could take
an archived item's number, and triage would decide on the wrong item. So once the marker
is there, an unstamped line is numbered one past the marker, every stamp in the body and
every typed line above it, wherever it sits. The next merge stamps it at that number
(stamp_unstamped), before its own stamps would move it. Until then, a line typed above
another unstamped one moves that one up, so type new lines at the end.

agent-context.sh (awk) and orchestrate.sh (jq) number items the same way, so change all
three together. The stamps and markers are HTML comments, and items are cleaned before
they're appended (sanitize.py defuses `<!--`), so only the pipeline can write one.

Scripts load this by path (python3 -I leaves their directory off sys.path):
    tracker = _sibling("tracker")
"""

import re
from dataclasses import dataclass

# Rotate past this. The tracker is rewritten whole on every merge, and GitHub documents a
# 65,536-character cap on issue bodies. It accepts the tracker past that today, but nothing
# says it always will.
THRESHOLD = 50_000
# The most one archive issue holds, under that documented cap.
ARCHIVE_MAX = 60_000
# Warn past this. Rotation moves only ticked lines, so a tracker that's mostly unticked
# can't shrink, and each merge adds to it. collect-followups.py and the daily summary
# (digest-facts.sh, which keeps its own copy of the number) warn while there's room left.
WARN = 60_000
# The least a rotation moves, in bytes of ticked lines. Without it, a tracker whose unticked
# lines alone pass THRESHOLD would make a tiny archive issue on every merge after a triage.
ROTATE_MIN = 10_000

CHECKLIST = re.compile(r"^([ \t]*[-*+][ \t]+\[)([ xX])(\][ \t]+)(.*?)[ \t]*$")
STAMP = re.compile(r"[ \t]*<!-- item: ([0-9]+) -->$")
LAST = re.compile(r"<!-- tracker-last-item: ([0-9]+) -->")
LAST_LINE = re.compile(r"(?m)^<!-- tracker-last-item: [0-9]+ -->\n?")
ARCHIVE_OF = re.compile(r"<!-- tracker-archive-of: ([0-9]+) -->")


@dataclass(frozen=True)
class Item:
    line: int  # its index among the body's lines
    number: int
    ticked: bool
    text: str  # without the stamp


def _lines(body: str) -> list[str]:
    # Split on \n alone, as agent-context.sh's awk does, so both number items the same way.
    return body.split("\n")


def stamp(number: int) -> str:
    return f"<!-- item: {number} -->"


def items(body: str) -> list[Item]:
    """Every checklist item, ticked or not, with its number."""
    lines = [
        (i, m, STAMP.search(m.group(4)))
        for i, line in enumerate(_lines(body))
        if (m := CHECKLIST.match(line.removesuffix("\r")))
    ]
    # Once a rotation has left its marker, a line without a stamp was typed in by hand, and
    # it goes past every number given, wherever it sits. Without one, it goes by position.
    floor: int | None = None
    if marks := LAST.findall(body):
        floor = max([int(n) for n in marks] + [int(s.group(1)) for _, _, s in lines if s])
    found: list[Item] = []
    n = top = 0  # the last number given, and the highest
    for i, m, s in lines:
        text = m.group(4)
        if s:
            n, text = int(s.group(1)), text[: s.start()]
        else:
            n = n + 1 if floor is None else max(top, floor) + 1
        top = max(top, n)
        found.append(Item(i, n, m.group(2) != " ", text))
    return found


def stamp_unstamped(body: str) -> str:
    """Once a rotation has left its marker, the body with every line stamped at its number.

    A line typed in by hand numbers past every stamp, so the next stamp appended would move
    it. collect-followups.py stamps it first, at the number triage already knows. Without
    a marker, lines go by position and nothing changes.
    """
    if not LAST.search(body):
        return body
    lines = _lines(body)
    for it in items(body):
        cr = "\r" if lines[it.line].endswith("\r") else ""
        line = lines[it.line].removesuffix(cr).rstrip(" \t")
        if not STAMP.search(line):
            lines[it.line] = f"{line} {stamp(it.number)}{cr}"
    return "\n".join(lines)


def unticked(body: str) -> dict[int, str]:
    """The unticked items' text, by number."""
    return {it.number: it.text for it in items(body) if not it.ticked}


def tick(body: str, numbers: set[int]) -> str:
    """The body with those items ticked, and every other byte left alone."""
    lines = _lines(body)
    for it in items(body):
        if it.number in numbers and not it.ticked:
            line = lines[it.line]
            m = CHECKLIST.match(line.removesuffix("\r"))
            assert m
            lines[it.line] = m.group(1) + "x" + line[m.end(1) + 1 :]
    return "\n".join(lines)


def _marked(body: str) -> int:
    """The highest number the body's tracker-last-item markers give, or 0 without one."""
    return max([int(n) for n in LAST.findall(body)] + [0])


def _last(body: str) -> int:
    """The highest number ever given: the marker's, or a higher one still in the body."""
    return max([it.number for it in items(body)] + [_marked(body)])


def next_number(body: str) -> int:
    """The number for the next item appended."""
    return _last(body) + 1


def needs_rotation(body: str) -> bool:
    """Over THRESHOLD, with at least ROTATE_MIN bytes of ticked lines to move."""
    if len(body.encode()) <= THRESHOLD:
        return False
    lines = _lines(body)
    ticked = sum(len(lines[it.line].encode()) + 1 for it in items(body) if it.ticked)
    return ticked >= ROTATE_MIN


def too_big(body: str) -> bool:
    """Past WARN bytes, getting close to GitHub's cap."""
    return len(body.encode()) > WARN


def rotate(body: str) -> tuple[str, list[str]]:
    """The live body without its ticked lines, and those lines, each stamped.

    Every line left is stamped too, so it keeps its number. Non-checklist lines (the intro,
    the triage-later marker) stay as they are. With nothing ticked, nothing changes.
    """
    found = items(body)
    if not any(it.ticked for it in found):
        return body, []
    lines = _lines(body)
    archived: list[str] = []
    gone: set[int] = set()
    for it in found:
        mark = "x" if it.ticked else " "
        line = f"- [{mark}] {it.text} {stamp(it.number)}"
        if it.ticked:
            archived.append(line)
            gone.add(it.line)
        else:
            lines[it.line] = line + ("\r" if lines[it.line].endswith("\r") else "")
    live = "\n".join(ln for i, ln in enumerate(lines) if i not in gone)
    live = LAST_LINE.sub("", live)
    if live and not live.endswith("\n"):
        live += "\n"
    return live + f"<!-- tracker-last-item: {_last(body)} -->\n", archived


def archive_of(body: str) -> int | None:
    """The tracker an archive issue's body belongs to, if it is one."""
    m = ARCHIVE_OF.search(body)
    return int(m.group(1)) if m else None


def archive_bodies(tracker: int, lines: list[str]) -> list[str]:
    """Archive issue bodies holding those lines, in order, none over ARCHIVE_MAX bytes."""
    head = (
        f"Ticked follow-ups moved out of #{tracker} to keep its body small. Each keeps the "
        "number triage knew it by, in the comment at the end of its line.\n\n"
    )
    tail = f"\n<!-- tracker-archive-of: {tracker} -->\n"
    room = ARCHIVE_MAX - len((head + tail).encode())
    bodies: list[str] = []
    chunk: list[str] = []
    size = 0
    for line in lines:
        cost = len(line.encode()) + 1
        if chunk and size + cost > room:
            bodies.append(head + "\n".join(chunk) + tail)
            chunk, size = [], 0
        chunk.append(line)
        size += cost
    if chunk:
        bodies.append(head + "\n".join(chunk) + tail)
    return bodies
