from datetime import date, timedelta
from itertools import pairwise

from connections.domain.windows import Window, backfill_target, plan_windows

TODAY = date(2026, 11, 28)


def _assert_contiguous(ws: list[Window]) -> None:
    for newer, older in pairwise(ws):
        assert older.until == newer.since - timedelta(days=1)


def test_plan_windows_incremental_only_when_backfilled() -> None:
    ws = plan_windows(today=TODAY, history_start=date(2025, 11, 1), since=None)
    assert ws == [Window(date(2026, 11, 14), date(2026, 11, 28), backfill=False)]


def test_plan_windows_incremental_only_when_history_start_is_exactly_the_target() -> None:
    ws = plan_windows(today=TODAY, history_start=date(2025, 11, 28), since=None)
    assert ws == [Window(date(2026, 11, 14), date(2026, 11, 28), backfill=False)]


def test_plan_windows_first_run_backfills_365_days_in_90_day_steps() -> None:
    ws = plan_windows(today=TODAY, history_start=None, since=None)
    assert ws[0] == Window(date(2026, 11, 14), date(2026, 11, 28), False)
    assert [w.backfill for w in ws[1:]] == [True] * 4
    assert ws[-1].since == date(2025, 11, 28)
    _assert_contiguous(ws)
    for w in ws[1:-1]:
        assert (w.until - w.since).days + 1 == 90
    assert (ws[-1].until - ws[-1].since).days + 1 <= 90


def test_plan_windows_resumes_from_history_start() -> None:
    ws = plan_windows(today=TODAY, history_start=date(2026, 5, 1), since=None)
    assert ws[0] == Window(date(2026, 11, 14), date(2026, 11, 28), False)
    backfill = ws[1:]
    assert backfill[0] == Window(date(2026, 5, 1) - timedelta(days=90), date(2026, 4, 30), True)
    assert backfill[-1].since == date(2025, 11, 28)
    _assert_contiguous(backfill)
    assert all(w.backfill for w in backfill)


def test_plan_windows_one_day_short_of_target_fetches_that_day() -> None:
    ws = plan_windows(today=TODAY, history_start=date(2025, 11, 29), since=None)
    assert ws[1:] == [Window(date(2025, 11, 28), date(2025, 11, 28), True)]


def test_plan_windows_since_overrides_everything() -> None:
    for history_start in (None, date(2026, 5, 1), date(2025, 1, 1)):
        ws = plan_windows(today=TODAY, history_start=history_start, since=date(2024, 3, 1))
        assert ws == [Window(date(2024, 3, 1), TODAY, backfill=False)]


def test_plan_windows_honours_custom_sizes() -> None:
    ws = plan_windows(
        today=TODAY, history_start=None, since=None, lookback_days=7, target_days=30, window_days=10
    )
    assert ws[0] == Window(date(2026, 11, 21), TODAY, False)
    assert [(w.since, w.until) for w in ws[1:]] == [
        (date(2026, 11, 11), date(2026, 11, 20)),
        (date(2026, 11, 1), date(2026, 11, 10)),
        (date(2026, 10, 29), date(2026, 10, 31)),
    ]


def test_backfill_target_is_365_days_back() -> None:
    assert backfill_target(TODAY) == date(2025, 11, 28)
