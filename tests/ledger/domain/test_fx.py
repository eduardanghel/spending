import json
from datetime import date
from decimal import Decimal
from pathlib import Path

from connections.domain.ecb import EcbQuote
from ledger.domain.fx import pick_rate, rates_to

FIXTURES = Path(__file__).resolve().parents[2] / "fixtures" / "frankfurter"
D = date(2026, 11, 20)


def quotes(name: str = "range_eur.json") -> list[EcbQuote]:
    rows = json.loads((FIXTURES / name).read_text(), parse_float=Decimal)
    return [EcbQuote(date.fromisoformat(r["date"]), r["quote"], r["rate"]) for r in rows]


def test_eur_rate_is_eurgbp() -> None:
    rates = rates_to(quotes(), "GBP")
    assert rates[(D, "EUR")] == Decimal("0.83415")
    assert rates[(D, "EUR")].as_tuple().exponent == -10  # one scale for every stored rate
    assert (D, "GBP") not in rates


def test_ron_rate_is_cross_rate_quantised() -> None:
    # 0.83415 / 5.3405 = 0.15619324031... which rounds to ...2403 at 10 places.
    assert rates_to(quotes(), "GBP")[(D, "RON")] == Decimal("0.1561932403")


def test_rates_quoted_in_eur_and_chf() -> None:
    # Worked by hand from EURGBP 0.83415, EURRON 5.3405, EURCHF 0.93, EURUSD 1.0850.
    # Into EUR: 1/0.83415 = 1.1988251514, 1/5.3405 = 0.1872483850, 1/1.0850 = 0.9216589862
    # Into CHF: EUR = 0.93, GBP = 0.93/0.83415 = 1.1149073908,
    #           RON = 0.93/5.3405 = 0.1741409980, USD = 0.93/1.0850 = 0.8571428571
    in_eur = rates_to(quotes(), "EUR")
    assert (D, "EUR") not in in_eur
    assert in_eur[(D, "GBP")] == Decimal("1.1988251514")
    assert in_eur[(D, "RON")] == Decimal("0.1872483850")
    assert in_eur[(D, "CHF")] == Decimal("1.0752688172")
    assert in_eur[(D, "USD")] == Decimal("0.9216589862")
    in_chf = rates_to(quotes(), "CHF")
    assert in_chf[(D, "EUR")] == Decimal("0.93")
    assert in_chf[(D, "GBP")] == Decimal("1.1149073908")
    assert in_chf[(D, "RON")] == Decimal("0.1741409980")
    assert in_chf[(D, "USD")] == Decimal("0.8571428571")
    assert (D, "CHF") not in in_chf
    # 19 Nov has no CHF quote, so that whole day is skipped.
    assert not any(day == date(2026, 11, 19) for day, _ in in_chf)


def test_quote_currency_the_ecb_does_not_publish_gives_nothing() -> None:
    assert rates_to(quotes(), "AED") == {}


def test_weekend_uses_friday() -> None:
    eur = {d: r for (d, c), r in rates_to(quotes("weekend.json"), "GBP").items() if c == "EUR"}
    saturday, monday = date(2026, 11, 21), date(2026, 11, 23)
    assert pick_rate(eur, saturday, latest_published=monday) == Decimal("0.83415")
    assert pick_rate(eur, monday, latest_published=monday) == Decimal("0.8350000000")


def test_today_before_publication_is_none() -> None:
    rates = {date(2026, 11, 20): Decimal("0.83415")}
    today = date(2026, 11, 21)
    assert pick_rate(rates, today, latest_published=date(2026, 11, 20)) is None
    assert pick_rate(rates, today, latest_published=None) is None


def test_gap_over_7_days_is_none() -> None:
    rates = {date(2026, 11, 10): Decimal("0.8")}
    latest = date(2026, 11, 30)
    assert pick_rate(rates, date(2026, 11, 17), latest_published=latest) == Decimal("0.8")
    assert pick_rate(rates, date(2026, 11, 18), latest_published=latest) is None
