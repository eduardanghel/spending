"""The Follow-ups tracker's items: how they're numbered, and how ticked ones are archived.

Triage addresses tracker items by number, so a number must never change or be reused. A
checklist line can end with a pipeline-written stamp, `<!-- item: N -->`, which gives its
number. A line without one is numbered one past the line before it, so a tracker with no
stamps is numbered by position, as it always was. collect-followups.py stamps each item
it appends, with a number past the highest ever given.

The tracker body is rewritten on every merge, and GitHub caps an issue body, so it can't
grow forever. Once it passes THRESHOLD bytes, its ticked lines move to closed archive
issues, ARCHIVE_MAX bytes at most each. Every line left behind is stamped first, so its
number survives the lines above it going. The live body keeps a marker,
`<!-- tracker-last-item: N -->`, with the highest number given, so an archived item's
number is never handed out again. A line added by hand after a rotation needs a stamp past
that marker: without one it takes the number after the line above, which may be taken.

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
    found: list[Item] = []
    n = 0
    for i, line in enumerate(_lines(body)):
        if m := CHECKLIST.match(line.removesuffix("\r")):
            text = m.group(4)
            if s := STAMP.search(text):
                n, text = int(s.group(1)), text[: s.start()]
            else:
                n += 1
            found.append(Item(i, n, m.group(2) != " ", text))
    return found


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


def _last(body: str) -> int:
    """The highest number ever given: the marker's, or a higher one still in the body."""
    marked = [int(n) for n in LAST.findall(body)]
    return max([it.number for it in items(body)] + marked + [0])


def next_number(body: str) -> int:
    """The number for the next item appended."""
    return _last(body) + 1


def needs_rotation(body: str) -> bool:
    return len(body.encode()) > THRESHOLD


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
