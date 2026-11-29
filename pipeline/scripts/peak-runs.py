"""How many agent runs started in the daily summary's period, and the most at once.

Reads a `gh run list --json createdAt,updatedAt,status` listing on stdin and prints two
fact lines. A finished run lasts from createdAt to updatedAt, and one still going lasts
until now. Runs that only touch (one ends as the next starts) don't count as overlapping.
Only runs created in the period are listed, so a run started before it isn't counted.

Usage: peak-runs.py < runs.json
"""

import json
import sys
from datetime import UTC, datetime
from typing import Any


def _at(stamp: str) -> datetime:
    return datetime.fromisoformat(stamp.replace("Z", "+00:00"))


def peak(runs: list[dict[str, Any]], now: datetime) -> int:
    """The most runs in flight at the same moment."""
    events: list[tuple[datetime, int]] = []
    for run in runs:
        start = _at(run["createdAt"])
        end = _at(run["updatedAt"]) if run.get("status") == "completed" else now
        events.append((start, 1))
        events.append((max(start, end), -1))
    # At the same moment, ends sort before starts, so touching runs don't overlap.
    events.sort()
    best = current = 0
    for _, step in events:
        current += step
        best = max(best, current)
    return best


def main() -> None:
    runs = json.load(sys.stdin)
    print(f"Agent runs started: {len(runs)}")
    print(f"Peak concurrency: {peak(runs, datetime.now(UTC))} runs at once")


if __name__ == "__main__":
    main()
