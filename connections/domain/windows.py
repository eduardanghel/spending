"""Which date windows ingest fetches for an account (spec S4.3)."""

from dataclasses import dataclass
from datetime import date, timedelta


@dataclass(frozen=True, slots=True)
class Window:
    since: date
    until: date
    backfill: bool


def backfill_target(today: date, target_days: int = 365) -> date:
    """The oldest date the automatic backfill reaches back to."""
    return today - timedelta(days=target_days)


def plan_windows(
    *,
    today: date,
    history_start: date | None,
    since: date | None,
    lookback_days: int = 14,
    target_days: int = 365,
    window_days: int = 90,
) -> list[Window]:
    """Newest first: the incremental window, then any backfill windows still owed.

    Backfill windows go backwards from `history_start` (or the start of the incremental
    window) without gaps, `window_days` long, the last one clipped at the target.
    `since` replaces all of it with one window, whatever `history_start` says.
    """
    if since is not None:
        return [Window(since, today, backfill=False)]
    incremental_since = today - timedelta(days=lookback_days)
    windows = [Window(incremental_since, today, backfill=False)]
    target = backfill_target(today, target_days)
    start = history_start if history_start is not None else incremental_since
    while start > target:
        window_since = max(start - timedelta(days=window_days), target)
        windows.append(Window(window_since, start - timedelta(days=1), backfill=True))
        start = window_since
    return windows
