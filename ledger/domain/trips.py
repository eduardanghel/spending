"""Trip detection from foreign spend, and trip names. Pure Python.

A day is foreign when any spend that day was in a country other than the home country on
that day, home when all of it was, and silent when nothing is known (no spend with a
country, or no home set yet). Two foreign days in a row open a trip; two home days in a
row close it; silent days and a lone home day change nothing.
"""

from collections import Counter
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import date, timedelta

import pycountry

MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")

# How long after the last foreign day a trip still counts as in progress.
OPEN_WINDOW_DAYS = 2


@dataclass(frozen=True, slots=True)
class Span:
    start: date
    end: date | None  # None while the trip may still be going on
    countries: tuple[str, ...]  # foreign countries, most days first
    last_foreign: date


def country_counts(countries: Iterable[str]) -> tuple[str, ...]:
    """Distinct non-blank codes, most frequent first, ties by code."""
    counts = Counter(code for code in countries if code)
    return tuple(sorted(counts, key=lambda code: (-counts[code], code)))


def trip_name(country: str, start: date) -> str:
    """For example "Japan, Sep 2026". An unknown code stands in for its own name."""
    found = pycountry.countries.get(alpha_2=country)
    name = country
    if found is not None:
        name = str(getattr(found, "common_name", None) or found.name)
    return f"{name}, {MONTHS[start.month - 1]} {start.year}"


def detect_trips(
    days: Mapping[date, frozenset[str]],
    home_on: Callable[[date], str | None],
    *,
    today: date,
) -> list[Span]:
    """Trips found in `days` (date -> countries of that day's spend), oldest first."""
    kinds: dict[date, str] = {}
    foreign_of: dict[date, frozenset[str]] = {}
    for d, countries in days.items():
        home = home_on(d)
        if home is None or not countries:
            continue
        foreign = frozenset(c for c in countries if c != home)
        kinds[d] = "foreign" if foreign else "home"
        foreign_of[d] = foreign

    spans: list[Span] = []
    start: date | None = None
    last_foreign = date.min
    counted: list[str] = []

    def close(end: date | None) -> None:
        assert start is not None
        spans.append(Span(start, end, country_counts(counted), last_foreign))

    for d in sorted(kinds):
        next_kind = kinds.get(d + timedelta(days=1))
        if start is None:
            if kinds[d] == "foreign" and next_kind == "foreign":
                start, last_foreign, counted = d, d, list(foreign_of[d])
        elif kinds[d] == "foreign":
            last_foreign = d
            counted.extend(foreign_of[d])
        elif next_kind == "home":
            close(last_foreign)
            start = None
    if start is not None:
        close(None if (today - last_foreign).days <= OPEN_WINDOW_DAYS else last_foreign)
    return spans
