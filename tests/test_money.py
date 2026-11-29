from decimal import Decimal
from typing import Any

import pytest

from spending.money import CurrencyMismatch, Money, minor_exponent, to_gbp


@pytest.mark.parametrize("bad", [1.0, True, Decimal("1"), "1"])
def test_money_rejects_non_int(bad: Any) -> None:
    with pytest.raises(TypeError):
        Money(bad, "GBP")


@pytest.mark.parametrize("code", ["gbp", "GB", "GBPX", "", "ZZZ", "XAU"])
def test_money_rejects_bad_currency(code: str) -> None:
    with pytest.raises(ValueError):
        Money(1, code)


@pytest.mark.parametrize("code", [None, 826, b"GBP"])
def test_money_rejects_non_str_currency(code: Any) -> None:
    with pytest.raises(TypeError):
        Money(1, code)


def test_add_same_currency() -> None:
    assert Money(150, "EUR") + Money(-50, "EUR") == Money(100, "EUR")


def test_add_mixed_currency_raises() -> None:
    with pytest.raises(CurrencyMismatch):
        Money(1, "EUR") + Money(1, "GBP")


def test_subtract_same_currency() -> None:
    assert Money(150, "EUR") - Money(200, "EUR") == Money(-50, "EUR")


def test_subtract_mixed_currency_raises() -> None:
    with pytest.raises(CurrencyMismatch):
        Money(1, "EUR") - Money(1, "GBP")


def test_negate() -> None:
    assert -Money(150, "EUR") == Money(-150, "EUR")
    assert -Money(0, "EUR") == Money(0, "EUR")


def test_equality_differs_by_currency() -> None:
    assert Money(1, "EUR") != Money(1, "GBP")


@pytest.mark.parametrize(
    ("code", "exp"),
    [
        ("GBP", 2),
        ("EUR", 2),
        ("RON", 2),
        ("JPY", 0),
        ("KRW", 0),
        ("ISK", 0),
        ("KWD", 3),
        ("BHD", 3),
        ("TND", 3),
        ("CLF", 4),
        ("UYW", 4),
        ("IQD", 3),
        ("VND", 0),
    ],
)
def test_minor_exponent(code: str, exp: int) -> None:
    assert minor_exponent(code) == exp


@pytest.mark.parametrize("code", ["gbp", "GB", "", "ZZZ", "XAU", "XXX"])
def test_minor_exponent_rejects_bad_code(code: str) -> None:
    with pytest.raises(ValueError):
        minor_exponent(code)


@pytest.mark.parametrize(
    ("money", "rate", "pence"),
    [
        (Money(1234, "GBP"), Decimal("1"), 1234),
        (Money(1000, "EUR"), Decimal("0.8350"), 835),
        (Money(1, "EUR"), Decimal("0.5"), 0),  # 0.5p -> 0 (half-even)
        (Money(3, "EUR"), Decimal("0.5"), 2),  # 1.5p -> 2
        (Money(5, "EUR"), Decimal("0.5"), 2),  # 2.5p -> 2
        (Money(-1, "EUR"), Decimal("0.5"), 0),
        (Money(-3, "EUR"), Decimal("0.5"), -2),
        (Money(1000, "JPY"), Decimal("0.0052"), 520),  # 1000 yen
        (Money(1000, "KWD"), Decimal("2.6"), 260),  # 1.000 KWD
        (Money(1005, "KWD"), Decimal("1"), 100),  # 100.5p -> 100 (half-even)
        (Money(1015, "KWD"), Decimal("1"), 102),  # 101.5p -> 102
        (Money(-1005, "KWD"), Decimal("1"), -100),
        (Money(1, "JPY"), Decimal("0.005"), 0),  # 0.5p -> 0
        (Money(3, "JPY"), Decimal("0.005"), 2),  # 1.5p -> 2
        (Money(-3, "JPY"), Decimal("0.005"), -2),
    ],
)
def test_to_gbp(money: Money, rate: Decimal, pence: int) -> None:
    assert to_gbp(money, rate) == pence


def test_to_gbp_rejects_float_rate() -> None:
    with pytest.raises(TypeError):
        to_gbp(Money(1, "EUR"), 0.5)  # type: ignore[arg-type]


def test_to_gbp_rejects_int_rate() -> None:
    with pytest.raises(TypeError):
        to_gbp(Money(1, "EUR"), 1)  # type: ignore[arg-type]


@pytest.mark.parametrize("rate", [Decimal("0"), Decimal("-0.5"), Decimal("NaN")])
def test_to_gbp_rejects_non_positive_rate(rate: Decimal) -> None:
    with pytest.raises(ValueError):
        to_gbp(Money(1, "EUR"), rate)
