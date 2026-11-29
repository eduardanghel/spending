from decimal import Decimal
from typing import Any

import pytest

from spending.money import CurrencyMismatch, Money, convert, minor_exponent, minor_units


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
def test_convert_to_gbp(money: Money, rate: Decimal, pence: int) -> None:
    assert convert(money, rate, "GBP") == Money(pence, "GBP")


@pytest.mark.parametrize(
    ("money", "rate", "to", "minor"),
    [
        (Money(100, "EUR"), Decimal("160"), "JPY", 160),  # 1 EUR -> 160 yen
        (Money(1, "EUR"), Decimal("150.5"), "JPY", 2),  # 1.505 yen -> 2
        (Money(1, "EUR"), Decimal("250"), "JPY", 2),  # 2.5 yen -> 2 (half-even)
        (Money(100, "GBP"), Decimal("0.3845"), "KWD", 384),  # 384.5 fils -> 384
        (Money(100, "GBP"), Decimal("0.3855"), "KWD", 386),  # 385.5 fils -> 386
        (Money(1000, "JPY"), Decimal("0.0061"), "EUR", 610),  # 1000 yen -> 6.10 EUR
        (Money(-1000, "USD"), Decimal("1.4"), "CLF", -140000),  # four decimal places
        (Money(250, "EUR"), Decimal("1"), "EUR", 250),
    ],
)
def test_convert_uses_the_target_currencys_minor_unit(
    money: Money, rate: Decimal, to: str, minor: int
) -> None:
    assert convert(money, rate, to) == Money(minor, to)


@pytest.mark.parametrize("currency", ["GBP", "EUR"])
def test_same_currency_rate_must_be_one(currency: str) -> None:
    money = Money(1234, currency)
    assert convert(money, Decimal("1"), currency) == money
    assert convert(money, Decimal("1.0000000000"), currency) == money
    for rate in (Decimal("0.9999999999"), Decimal("1.0000000001"), Decimal("2")):
        with pytest.raises(ValueError, match="same currency"):
            convert(money, rate, currency)


def test_negative_half_unit_tie() -> None:
    # -1500 bani is -15 RON; at 0.215 that is -3.225 GBP, so -322.5p, which ties to -322.
    assert convert(Money(-1500, "RON"), Decimal("0.215"), "GBP") == Money(-322, "GBP")


@pytest.mark.parametrize("to", ["gbp", "ZZZ", "XAU", ""])
def test_convert_rejects_a_bad_target(to: str) -> None:
    with pytest.raises(ValueError):
        convert(Money(1, "EUR"), Decimal("1"), to)


def test_convert_rejects_float_rate() -> None:
    with pytest.raises(TypeError):
        convert(Money(1, "EUR"), 0.5, "GBP")  # type: ignore[arg-type]


def test_convert_rejects_int_rate() -> None:
    with pytest.raises(TypeError):
        convert(Money(1, "EUR"), 1, "GBP")  # type: ignore[arg-type]


@pytest.mark.parametrize("rate", [Decimal("0"), Decimal("-0.5"), Decimal("NaN")])
def test_convert_rejects_non_positive_rate(rate: Decimal) -> None:
    with pytest.raises(ValueError):
        convert(Money(1, "EUR"), rate, "GBP")


def test_convert_rounds_once_even_beyond_default_decimal_precision() -> None:
    # 18 digits x 10 digits is past Decimal's default 28-digit context, which would
    # round the product before the final quantize and so round twice.
    minor, rate = 406404257899055657, Decimal("651676811.5540163662")
    exact_numerator = minor * 6516768115540163662  # x 10^-10
    quotient, remainder = divmod(exact_numerator, 10**10)
    half = 10**10 // 2
    expected = quotient + (remainder > half or (remainder == half and quotient % 2 == 1))
    assert convert(Money(minor, "EUR"), rate, "GBP") == Money(expected, "GBP")


@pytest.mark.parametrize(
    ("value", "currency", "expected"),
    [
        ("19.990", "GBP", 1999),
        ("-19.99", "GBP", -1999),
        ("0", "GBP", 0),
        ("1500", "JPY", 1500),
        ("1.234", "KWD", 1234),
        ("1E+2", "GBP", 10000),
    ],
)
def test_minor_units_is_exact(value: str, currency: str, expected: int) -> None:
    assert minor_units(Decimal(value), currency) == expected


@pytest.mark.parametrize(
    ("value", "currency"),
    [
        ("19.999", "GBP"),
        ("1500.5", "JPY"),
        ("1.2345", "KWD"),
        ("NaN", "GBP"),
        ("Infinity", "GBP"),
        ("-Infinity", "GBP"),
        ("1234567890123456789012345678.99", "GBP"),
        ("1E+999999", "GBP"),
        ("1E-999999", "GBP"),
    ],
)
def test_minor_units_refuses_to_round(value: str, currency: str) -> None:
    with pytest.raises(ValueError):
        minor_units(Decimal(value), currency)
