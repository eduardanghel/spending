from datetime import date, timedelta

import pytest

from insights.domain.subscriptions import (
    INTERVALS,
    Charge,
    Series,
    detect,
    is_ended,
    is_overdue,
    monthly_equivalent,
    new_charge_size,
)

START = date(2025, 1, 1)
TODAY = date(2027, 6, 1)


def at(offset: int, amount: int = 1000) -> Charge:
    return Charge(START + timedelta(days=offset), amount)


def run(charges: list[Charge], today: date = TODAY) -> list[Series]:
    return detect("synthflix", "GBP", charges, today=today)


def test_monthly_three_charges_detected() -> None:
    [s] = run([at(0), at(30), at(60)])
    assert (s.merchant, s.currency, s.interval_days) == ("synthflix", "GBP", 30)
    assert s.charges == (at(0), at(30), at(60))
    assert s.typical_amount == 1000
    assert s.last_seen == START + timedelta(days=60)
    assert s.price_rise is None


def test_two_monthly_not_enough() -> None:
    assert run([at(0), at(30)]) == []


def test_annual_two_charges_detected() -> None:
    [s] = run([at(0, 5000), at(365, 5000)])
    assert s.interval_days == 365
    assert len(s.charges) == 2


def test_single_charge_never_detected() -> None:
    assert run([at(0)]) == []
    assert run([]) == []


def _chain_with_first_gap(interval: int, delta: int) -> list[Charge]:
    """First gap is interval+delta, later gaps exactly the interval (annual needs just two)."""
    first = interval + delta
    if interval == 365:
        return [at(0), at(first)]
    return [at(0), at(first), at(first + interval)]


@pytest.mark.parametrize("interval", INTERVALS)
@pytest.mark.parametrize(("delta", "fits"), [(-3, True), (3, True), (-4, False), (4, False)])
def test_gap_plus_minus_3_ok_4_not(interval: int, delta: int, fits: bool) -> None:
    found = [s for s in run(_chain_with_first_gap(interval, delta)) if s.interval_days == interval]
    assert bool(found) is fits


def test_early_charge_inside_window_is_skipped_not_chained() -> None:
    # A charge 10 days after the last one is too soon for monthly: skipped.
    [s] = run([at(0), at(10), at(30), at(60)])
    assert s.interval_days == 30
    assert s.charges == (at(0), at(30), at(60))


def test_late_charge_stops_the_chain() -> None:
    assert run([at(0), at(30), at(70)]) == []


def test_amount_10_percent_ok_10_1_breaks() -> None:
    [s] = run([at(0, 1000), at(30, 1000), at(60, 1100)])
    assert len(s.charges) == 3
    [s] = run([at(0, 1000), at(30, 1000), at(60, 900)])
    assert len(s.charges) == 3
    assert run([at(0, 10000), at(30, 10000), at(60, 11010)]) == []
    assert run([at(0, 10000), at(30, 10000), at(60, 8990)]) == []


def test_amount_that_does_not_fit_is_skipped_and_chain_continues() -> None:
    # The 5000 charge is inside the window (gap 30) but off in amount: skipped, not a break.
    # Day 62 is then 32 days after day 30, still in the window, and fits.
    [s] = run([at(0), at(30), at(60, 5000), at(62), at(90)])
    assert s.charges == (at(0), at(30), at(62), at(90))


def test_price_rise_over_5_percent_flagged_exactly_5_not() -> None:
    [s] = run([at(0, 10000), at(30, 10000), at(60, 10000), at(90, 10500)])
    assert s.price_rise is None
    [s] = run([at(0, 10000), at(30, 10000), at(60, 10000), at(90, 10501)])
    assert s.price_rise == (10000, 10501)


def test_price_rise_uses_lower_median_of_up_to_three_before() -> None:
    [s] = run([at(0, 1000), at(30, 1020), at(60, 1040), at(90, 1100)])
    assert s.price_rise == (1020, 1100)
    # Only two before the newest: lower median is the smaller.
    [s] = run([at(0, 1000), at(30, 1040), at(60, 1100)])
    assert s.price_rise == (1000, 1100)


def test_typical_amount_is_lower_median_of_last_three() -> None:
    [s] = run([at(0, 1000), at(30, 1050), at(60, 1020), at(90, 1030)])
    assert s.typical_amount == 1030


def test_typical_amount_two_charges_is_the_smaller() -> None:
    [s] = run([at(0, 5000), at(365, 5400)])
    assert s.typical_amount == 5000


def test_same_day_charges_count_once() -> None:
    assert run([at(0), at(0), at(30)]) == []
    [s] = run([at(0, 900), at(0, 1000), at(30), at(60)])
    assert s.charges[0] == at(0, 1000)
    assert len(s.charges) == 3


def test_feb_28_after_jan_31_fits_monthly() -> None:
    days = [date(2026, 1, 31), date(2026, 2, 28), date(2026, 3, 31)]
    [s] = run([Charge(d, 999) for d in days])
    assert s.interval_days == 30


def test_longest_chain_wins_then_shorter_interval() -> None:
    # The longest chain wins: five weekly charges beat any shorter chain.
    [s] = run([at(7 * i) for i in range(5)])
    assert s.interval_days == 7
    assert len(s.charges) == 5
    # A longer chain beats a shorter one: 0, 30, 60, 90 is four monthly charges, while
    # the 91-day interval only fits 0 and 90.
    [s] = run([at(0), at(30), at(60), at(90)])
    assert s.interval_days == 30
    assert len(s.charges) == 4


def test_equal_length_prefers_shorter_interval() -> None:
    # Two chains of equal length share day 14: weekly 0, 7, 14 and monthly 14, 44, 74.
    # The shorter interval wins the tie and takes day 14, which leaves monthly with only
    # 44 and 74, too few to qualify.
    result = run([at(0), at(7), at(14), at(44), at(74)])
    assert [s.interval_days for s in result] == [7]


def test_multiple_series_per_group_one_per_interval() -> None:
    weekly = [at(7 * i, 300) for i in range(4)]
    monthly = [at(400 + 30 * i, 5000) for i in range(3)]
    result = run(weekly + monthly)
    assert [s.interval_days for s in result] == [7, 30]
    assert [len(s.charges) for s in result] == [4, 3]


def test_charges_after_today_are_ignored() -> None:
    today = START + timedelta(days=60)
    assert run([at(0), at(30), at(61)], today=today) == []
    [s] = run([at(0), at(30), at(60), at(90)], today=today)
    assert len(s.charges) == 3


def test_unsorted_input() -> None:
    [s] = run([at(60), at(0), at(30)])
    assert s.charges == (at(0), at(30), at(60))


def test_ended_after_two_missed() -> None:
    [s] = run([at(0), at(30), at(60)])
    last = s.last_seen
    assert not is_ended(s, last + timedelta(days=63))
    assert is_ended(s, last + timedelta(days=64))
    assert not is_overdue(last, 7, last + timedelta(days=17))
    assert is_overdue(last, 7, last + timedelta(days=18))
    assert not is_overdue(last, 365, last + timedelta(days=733))
    assert is_overdue(last, 365, last + timedelta(days=734))


def _monthly_of(series: list[Series]) -> Series:
    [s] = [x for x in series if x.interval_days == 30]
    return s


def test_live_chain_beats_longer_ended_chain() -> None:
    # Four monthly charges, a long pause, then three more that are still going. The old
    # chain is longer but has ended, so the live one is the monthly series.
    old = [at(30 * i) for i in range(4)]
    new = [at(300 + 30 * i) for i in range(3)]
    s = _monthly_of(run(old + new, today=START + timedelta(days=365)))
    assert s.charges == tuple(new)


def test_live_chain_after_late_charge_beats_ten_charge_history() -> None:
    # Ten charges on schedule, one 35 days late (which breaks the chain), then four more
    # on schedule. The new four-charge chain is the one still running.
    old = [at(30 * i) for i in range(10)]
    new = [at(305 + 30 * i) for i in range(4)]
    s = _monthly_of(run(old + new, today=START + timedelta(days=400)))
    assert s.charges == tuple(new)


def test_stale_history_of_the_same_rhythm_is_consumed() -> None:
    # The old monthly charges must not resurface as a quarterly series (0, 90, 180, 270)
    # once the live monthly chain has been chosen.
    old = [at(30 * i) for i in range(10)]
    new = [at(305 + 30 * i) for i in range(4)]
    [s] = run(old + new, today=START + timedelta(days=400))
    assert s.interval_days == 30
    assert s.charges == tuple(new)


def test_monthly_and_annual_at_one_merchant_both_found() -> None:
    annual = [at(0, 5000), at(365, 5000)]
    monthly = [at(300 + 30 * i, 1000) for i in range(3)]
    result = run(annual + monthly, today=START + timedelta(days=370))
    assert [(s.interval_days, s.charges) for s in result] == [
        (30, tuple(monthly)),
        (365, tuple(annual)),
    ]


# --- new_charge_size: the charge that raised the price (spec S4.4) --------------------------


def test_new_charge_size_picks_largest_same_folded_merchant() -> None:
    charges = [("Gym Club", 3500), ("  GYM   club ", 3600), ("Gym Clubs", 9000), ("Other", 8000)]

    assert new_charge_size("gym club", charges) == 3600


def test_new_charge_size_none_without_a_match() -> None:
    assert new_charge_size("gym club", []) is None
    assert new_charge_size("gym club", [("Other", 3500), ("", 100)]) is None


@pytest.mark.parametrize(
    ("amount", "interval", "expected"),
    [(999, 30, 999), (1000, 7, 4285), (36500, 365, 3000), (1000, 91, 329), (1, 365, 0)],
)
def test_monthly_equivalent_floors_to_integer(amount: int, interval: int, expected: int) -> None:
    assert monthly_equivalent(amount, interval) == expected
