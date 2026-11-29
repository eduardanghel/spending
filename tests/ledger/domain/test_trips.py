from datetime import date, timedelta

from ledger.domain.trips import Span, country_counts, detect_trips, trip_name

D = date(2026, 9, 1)
TODAY = date(2027, 1, 1)


def gb(day: date) -> str | None:
    return "GB"


def build(start: date, kinds: list[str]) -> dict[date, frozenset[str]]:
    """One entry per day: 'F' Japan, 'H' home GB, 'M' both, 'S' silent (omitted)."""
    table = {"F": frozenset({"JP"}), "H": frozenset({"GB"}), "M": frozenset({"GB", "JP"})}
    return {start + timedelta(days=i): table[k] for i, k in enumerate(kinds) if k != "S"}


def run(kinds: str, today: date = TODAY) -> list[Span]:
    return detect_trips(build(D, list(kinds)), gb, today=today)


def day(n: int) -> date:
    return D + timedelta(days=n)


def test_two_foreign_days_open_trip() -> None:
    assert run("HFFHH") == [Span(day(1), day(2), ("JP",), day(2))]


def test_one_foreign_day_not_a_trip() -> None:
    assert run("HHFHH") == []


def test_foreign_silent_foreign_does_not_open() -> None:
    assert run("HFSFHH") == []


def test_two_home_days_close() -> None:
    assert run("FFHHFF") == [
        Span(day(0), day(1), ("JP",), day(1)),
        Span(day(4), day(5), ("JP",), day(5)),
    ]


def test_single_home_day_inside_trip_does_not_close() -> None:
    assert run("FFHFFHH") == [Span(day(0), day(4), ("JP",), day(4))]


def test_silent_days_neither_break_nor_close() -> None:
    assert run("FFSSFFHH") == [Span(day(0), day(5), ("JP",), day(5))]


def test_home_silent_home_does_not_close() -> None:
    assert run("FFHSHF HH".replace(" ", "")) == [Span(day(0), day(5), ("JP",), day(5))]


def test_mixed_day_is_foreign() -> None:
    assert run("MMHH") == [Span(day(0), day(1), ("JP",), day(1))]


def test_open_trip_has_no_end() -> None:
    days = build(D, list("FF"))
    assert detect_trips(days, gb, today=day(3)) == [Span(day(0), None, ("JP",), day(1))]


def test_old_unclosed_trip_ends_at_last_foreign_day() -> None:
    days = build(D, list("FF"))
    assert detect_trips(days, gb, today=day(4)) == [Span(day(0), day(1), ("JP",), day(1))]


def test_move_changes_home_from_since() -> None:
    def home_on(d: date) -> str | None:
        return "GB" if d < date(2026, 6, 1) else "FR"

    days = {
        date(2026, 5, 30): frozenset({"FR"}),
        date(2026, 5, 31): frozenset({"FR"}),
        date(2026, 6, 1): frozenset({"FR"}),
        date(2026, 6, 2): frozenset({"FR"}),
        date(2026, 6, 3): frozenset({"FR"}),
    }
    assert detect_trips(days, home_on, today=date(2027, 1, 1)) == [
        Span(date(2026, 5, 30), date(2026, 5, 31), ("FR",), date(2026, 5, 31))
    ]


def test_trip_countries_ordered_by_days() -> None:
    days = {
        day(0): frozenset({"JP"}),
        day(1): frozenset({"KR", "JP"}),
        day(2): frozenset({"KR"}),
        day(3): frozenset({"KR"}),
    }
    [span] = detect_trips(days, gb, today=TODAY)
    assert span.countries == ("KR", "JP")


def test_name_most_frequent_country_and_start_month() -> None:
    assert country_counts(["JP", "FR", "FR", "", "DE", "JP", "FR"]) == ("FR", "JP", "DE")
    assert country_counts(["JP", "DE"]) == ("DE", "JP")
    assert country_counts([]) == ()
    assert trip_name("JP", date(2026, 9, 3)) == "Japan, Sep 2026"
    assert trip_name("TW", date(2027, 1, 1)) == "Taiwan, Jan 2027"
    assert trip_name("ZZ", date(2026, 12, 1)) == "ZZ, Dec 2026"


def test_no_home_means_no_trips() -> None:
    assert detect_trips(build(D, list("FFFF")), lambda d: None, today=TODAY) == []
