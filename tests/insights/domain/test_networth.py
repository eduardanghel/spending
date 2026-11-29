import random
from collections.abc import Sequence
from datetime import date, timedelta

from insights.domain.networth import AccountMeta, NetWorthDay, SnapshotPoint, series, thin

D = date(2026, 1, 1)


def day(n: int) -> date:
    return D + timedelta(days=n)


def pt(account_id: int, n: int, amount: int | None, cur: str = "GBP") -> SnapshotPoint:
    return SnapshotPoint(account_id, day(n), amount, cur if amount is not None else "")


def meta(
    account_id: int, group: str = "cash", country: str = "GB", active: bool = True
) -> AccountMeta:
    return AccountMeta(account_id, group, country, active)


def run(
    points: Sequence[SnapshotPoint], accounts: Sequence[AccountMeta], start: int = 0, end: int = 5
) -> list[NetWorthDay]:
    return series(points, accounts, start=day(start), end=day(end), currency="GBP")


def test_carry_forward_between_snapshots() -> None:
    days = run([pt(1, 0, 100), pt(1, 3, 250)], [meta(1)])
    assert [d.day for d in days] == [day(i) for i in range(6)]
    assert [d.total for d in days] == [100, 100, 100, 250, 250, 250]
    assert days[1].by_group == {"cash": 100}
    assert days[1].by_country == {"GB": 100}


def test_nothing_before_first_snapshot() -> None:
    days = run([pt(1, 2, 500)], [meta(1)])
    assert [d.total for d in days] == [0, 0, 500, 500, 500, 500]
    assert [d.accounts for d in days] == [0, 0, 1, 1, 1, 1]


def test_point_before_start_seeds_carry_forward() -> None:
    days = run([pt(1, -10, 70)], [meta(1)], start=0, end=1)
    assert [d.total for d in days] == [70, 70]


def test_inactive_stops_after_last_snapshot() -> None:
    days = run(
        [pt(1, 1, 100), pt(1, 2, 120), pt(2, 0, 10)],
        [meta(1, active=False), meta(2)],
    )
    assert [d.total for d in days] == [10, 110, 130, 10, 10, 10]
    assert [d.accounts for d in days] == [1, 2, 2, 1, 1, 1]


def test_unconverted_counted_not_zero() -> None:
    points = [pt(1, 0, 100), pt(2, 0, None), pt(3, 0, 40, "EUR")]
    days = run(points, [meta(1), meta(2), meta(3)], end=0)
    assert days[0].total == 100
    assert days[0].accounts == 3
    assert days[0].unconverted == 2
    assert days[0].by_group == {"cash": 100}


def test_carried_point_keeps_its_own_amount() -> None:
    days = run([pt(1, 0, 100), pt(1, 2, None)], [meta(1)], end=3)
    assert [d.total for d in days] == [100, 100, 0, 0]
    assert [d.unconverted for d in days] == [0, 0, 1, 1]


def test_card_negative_reduces_total() -> None:
    days = run(
        [pt(1, 0, 1000), pt(2, 0, -300), pt(3, 0, -200)],
        [meta(1), meta(2, "cards", "US"), meta(3, "loans", "")],
        end=0,
    )
    assert days[0].total == 500
    assert days[0].by_group == {"cash": 1000, "cards": -300, "loans": -200}
    assert days[0].by_country == {"GB": 1000, "US": -300, "": -200}


def test_empty_day_has_zero_accounts() -> None:
    days = run([pt(9, 0, 5)], [meta(1)], end=1)
    for d in days:
        assert (d.total, d.accounts, d.unconverted) == (0, 0, 0)
        assert d.by_group == {} and d.by_country == {}


def test_unsorted_points_and_unknown_accounts() -> None:
    days = run([pt(1, 3, 9), pt(1, 1, 4), pt(7, 0, 1000)], [meta(1)])
    assert [d.total for d in days] == [0, 4, 4, 9, 9, 9]


def oracle(
    points: Sequence[SnapshotPoint], accounts: Sequence[AccountMeta], on: date
) -> NetWorthDay:
    """The rules written the slow way: look every account up afresh for the day."""
    total = counted = unconverted = 0
    by_group: dict[str, int] = {}
    by_country: dict[str, int] = {}
    for a in accounts:
        own = [p for p in points if p.account_id == a.account_id]
        before = [p for p in own if p.as_of <= on]
        if not before:
            continue
        if not a.is_active and on > max(p.as_of for p in own):
            continue
        newest = max(before, key=lambda p: p.as_of)
        counted += 1
        if newest.amount_reporting is None or newest.reporting_currency != "GBP":
            unconverted += 1
            continue
        total += newest.amount_reporting
        by_group[a.group] = by_group.get(a.group, 0) + newest.amount_reporting
        by_country[a.country] = by_country.get(a.country, 0) + newest.amount_reporting
    return NetWorthDay(on, total, by_group, by_country, counted, unconverted)


def test_breakdowns_sum_to_total() -> None:
    rng = random.Random(20260101)  # noqa: S311 (seeded test data)
    groups = ["cash", "investments", "pension", "cards", "loans"]
    countries = ["GB", "US", "DE", ""]
    for _ in range(50):
        accounts = [
            meta(i, rng.choice(groups), rng.choice(countries), rng.random() < 0.7)
            for i in range(rng.randint(1, 8))
        ]
        points = []
        for a in accounts:
            for n in rng.sample(range(-5, 25), rng.randint(0, 6)):
                kind = rng.random()
                if kind < 0.15:
                    points.append(pt(a.account_id, n, None))
                elif kind < 0.3:
                    points.append(pt(a.account_id, n, rng.randint(-999, 999), "EUR"))
                else:
                    points.append(pt(a.account_id, n, rng.randint(-100_000, 100_000)))
        for d in run(points, accounts, start=0, end=20):
            assert sum(d.by_group.values()) == d.total == sum(d.by_country.values())
            assert d.unconverted <= d.accounts
        got = run(points, accounts, start=0, end=20)
        assert got == [oracle(points, accounts, day(n)) for n in range(21)]


def _days(start: date, n: int) -> list[NetWorthDay]:
    return [NetWorthDay(start + timedelta(days=i), i, {}, {}, 1, 0) for i in range(n)]


def test_thin_leaves_a_year_alone() -> None:
    days = _days(date(2025, 11, 29), 367)  # spans 366 days
    assert thin(days) == days


def test_thin_keeps_sundays_and_last_day() -> None:
    days = _days(date(2025, 11, 28), 368)  # spans 367 days
    kept = thin(days)
    assert all(d.day.weekday() == 6 for d in kept[:-1])
    assert kept[-1] == days[-1]
    assert len(kept) == sum(1 for d in days if d.day.weekday() == 6) + (
        0 if days[-1].day.weekday() == 6 else 1
    )


def test_thin_empty() -> None:
    assert thin([]) == []
