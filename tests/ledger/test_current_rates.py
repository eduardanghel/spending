"""The rate a derived amount is converted at: the newest cached ECB rate, if fresh enough."""

from datetime import date
from decimal import Decimal

import pytest
from django.test import override_settings
from pytest_django.fixtures import DjangoAssertNumQueries

from ledger.selectors import current_rates
from tests.factories import FxRateFactory

pytestmark = pytest.mark.django_db

TODAY = date(2026, 11, 30)  # a Monday


def _rate(day: date, currency: str, rate: str, quote: str = "GBP") -> None:
    FxRateFactory.create(date=day, currency=currency, quote_currency=quote, rate=Decimal(rate))


def test_newest_rate_on_or_before_today() -> None:
    _rate(date(2026, 11, 26), "EUR", "0.86")
    _rate(date(2026, 11, 27), "EUR", "0.87")
    _rate(date(2026, 12, 1), "EUR", "0.99")  # after today: never used
    assert current_rates({"EUR"}, TODAY) == {"EUR": Decimal("0.87")}


def test_rate_older_than_seven_days_is_not_used() -> None:
    _rate(date(2026, 11, 23), "EUR", "0.86")  # exactly seven days back: still fresh
    _rate(date(2026, 11, 22), "CHF", "0.90")  # eight days back: stale
    assert current_rates({"EUR", "CHF"}, TODAY) == {"EUR": Decimal("0.86")}


def test_only_rates_into_the_reporting_currency() -> None:
    _rate(date(2026, 11, 27), "USD", "0.79")
    _rate(date(2026, 11, 27), "USD", "0.92", quote="EUR")
    assert current_rates({"USD"}, TODAY) == {"USD": Decimal("0.79")}
    with override_settings(REPORTING_CURRENCY="EUR"):
        assert current_rates({"USD"}, TODAY) == {"USD": Decimal("0.92")}


def test_no_currencies_asked_no_query(django_assert_num_queries: DjangoAssertNumQueries) -> None:
    with django_assert_num_queries(0):
        assert current_rates(set(), TODAY) == {}


def test_reporting_currency_needs_no_rate_or_query(
    django_assert_num_queries: DjangoAssertNumQueries,
) -> None:
    with django_assert_num_queries(0):
        assert current_rates({"GBP"}, TODAY) == {}
