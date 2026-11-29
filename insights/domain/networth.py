"""Daily net worth from balance snapshots (spec S4.9). Pure Python: no Django imports.

On each day an account counts with its newest snapshot dated on or before that day, and
not at all before its first one. An inactive account counts up to its last snapshot's day
and then drops out; an active one carries its last snapshot forward. A carried snapshot
keeps its own reporting amount and is never converted again. A snapshot with no amount in
the requested currency is counted in `unconverted` and left out of every sum, never
treated as zero. Cards and loans are already negative in the data, so signs are not
flipped here.
"""

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, timedelta

GROUP_OF = {
    "current": "cash",
    "savings": "cash",
    "broker": "investments",
    "pension": "pension",
    "card": "cards",
    "loan": "loans",
}


@dataclass(frozen=True, slots=True)
class SnapshotPoint:
    account_id: int
    as_of: date
    amount_reporting: int | None
    reporting_currency: str


@dataclass(frozen=True, slots=True)
class AccountMeta:
    account_id: int
    group: str
    country: str
    is_active: bool


@dataclass(frozen=True, slots=True)
class NetWorthDay:
    day: date
    total: int
    by_group: dict[str, int]
    by_country: dict[str, int]
    accounts: int
    unconverted: int


def series(
    points: Iterable[SnapshotPoint],
    accounts: Iterable[AccountMeta],
    *,
    start: date,
    end: date,
    currency: str,
) -> list[NetWorthDay]:
    """One `NetWorthDay` per day from `start` to `end`, both included."""
    meta = {a.account_id: a for a in accounts}
    per_account: dict[int, list[SnapshotPoint]] = {}
    for p in points:
        if p.account_id in meta:
            per_account.setdefault(p.account_id, []).append(p)
    for pts in per_account.values():
        pts.sort(key=lambda p: p.as_of)

    # Per account: its sorted points, the index of the newest one on or before the day.
    cursor = dict.fromkeys(per_account, -1)
    result: list[NetWorthDay] = []
    n_days = (end - start).days + 1
    for offset in range(n_days):
        today = start + timedelta(days=offset)
        total = 0
        by_group: dict[str, int] = {}
        by_country: dict[str, int] = {}
        counted = 0
        unconverted = 0
        for account_id, pts in per_account.items():
            i = cursor[account_id]
            while i + 1 < len(pts) and pts[i + 1].as_of <= today:
                i += 1
            cursor[account_id] = i
            if i < 0:
                continue
            account = meta[account_id]
            point = pts[i]
            if not account.is_active and today > pts[-1].as_of:
                continue
            counted += 1
            amount = point.amount_reporting
            if amount is None or point.reporting_currency != currency:
                unconverted += 1
                continue
            total += amount
            by_group[account.group] = by_group.get(account.group, 0) + amount
            by_country[account.country] = by_country.get(account.country, 0) + amount
        result.append(NetWorthDay(today, total, by_group, by_country, counted, unconverted))
    return result


THIN_AFTER_DAYS = 366
_SUNDAY = 6


def thin(days: list[NetWorthDay]) -> list[NetWorthDay]:
    """Weekly points for a long series: only Sundays and the last day.

    A series spanning no more than `THIN_AFTER_DAYS` days is returned as it is.
    """
    if not days or (days[-1].day - days[0].day).days <= THIN_AFTER_DAYS:
        return days
    kept = [d for d in days[:-1] if d.day.weekday() == _SUNDAY]
    kept.append(days[-1])
    return kept
