"""Money, stored and handled one way everywhere.

Money is an `int` of minor units (pence, cents; signed, negative means money out) plus
an ISO 4217 currency code. FX rates are `Decimal`. Never floats. Models store this as a
`BigIntegerField` plus a `CharField(max_length=3)`; FX rates as `DecimalField`.

Currency facts (which codes exist, how many decimal places each has) come from the
`iso4217` package, a copy of the ISO list, never from a table of our own. This module
doesn't import Django, so the domain code can use it. Django-specific helpers live in
`spending/constraints.py`.
"""

import re
from dataclasses import dataclass
from decimal import ROUND_HALF_EVEN, Decimal, localcontext

from iso4217 import Currency

FX_RATE_DIGITS = 20
FX_RATE_DECIMALS = 10

_CURRENCY_RE = re.compile(r"[A-Z]{3}")

# The largest ISO 4217 minor unit (CLF, UYW), the bound the API schema promises clients.
MONEY_EXPONENT_MAX = 4

_MAX_MINOR_DIGITS = 18  # fits a signed 64-bit BigIntegerField; stops absurd exponents
# A stored amount (19 digits) times a stored rate (20 digits) is exact at this precision.
_EXACT_PRECISION = 60


def _iso_exponent(code: str) -> int | None:
    """The ISO 4217 minor unit for `code`, from the `iso4217` package's copy of the list.

    None for codes that aren't in the list or have no minor unit (gold, "no currency").
    """
    try:
        return Currency(code).exponent
    except ValueError:
        return None


class CurrencyMismatch(ValueError):
    """Raised when arithmetic mixes two currencies."""


def _check_currency(currency: object) -> str:
    if not isinstance(currency, str):
        raise TypeError(f"currency must be str, got {type(currency).__name__}")
    if _CURRENCY_RE.fullmatch(currency) is None:
        raise ValueError(f"currency must be three upper-case ASCII letters, got {currency!r}")
    if _iso_exponent(currency) is None:
        raise ValueError(f"{currency!r} is not an ISO 4217 currency with a minor unit")
    return currency


def currency_code(currency: object) -> str:
    """`currency` if it is an ISO 4217 code with a minor unit; ValueError otherwise."""
    return _check_currency(currency)


def minor_exponent(currency: str) -> int:
    """Number of decimal places between the major and minor unit (GBP 2, JPY 0, KWD 3)."""
    exponent = _iso_exponent(_check_currency(currency))
    assert exponent is not None  # _check_currency refuses codes without one
    return exponent


def minor_units(value: Decimal, currency: str) -> int:
    """Exact `Decimal` to minor units. Never rounds: raises `ValueError` instead.

    Raises if the value is not finite or has more decimal places than the currency's
    exponent allows once trailing zeros are dropped.
    """
    exponent = minor_exponent(currency)
    if not value.is_finite():
        raise ValueError("amount must be finite")
    # Integer arithmetic on the digit tuple, so the ambient decimal context (precision,
    # traps) can neither round the value nor raise something other than ValueError.
    sign, digits, exp = value.as_tuple()
    assert isinstance(exp, int)  # finite
    coefficient = int("".join(map(str, digits)))
    if coefficient == 0:
        return 0
    shift = exp + exponent
    if shift >= 0:
        if len(digits) + shift > _MAX_MINOR_DIGITS:
            raise ValueError("amount is too large")
        magnitude = coefficient * 10**shift
    else:
        if -shift > len(digits):
            raise ValueError(f"{value} has more decimal places than {currency} allows")
        magnitude, remainder = divmod(coefficient, 10**-shift)
        if remainder:
            raise ValueError(f"{value} has more decimal places than {currency} allows")
    return int(-magnitude if sign else magnitude)


@dataclass(frozen=True, slots=True)
class Money:
    minor: int
    currency: str

    def __post_init__(self) -> None:
        # `type(...) is int` rather than isinstance, so bool is rejected too.
        if type(self.minor) is not int:
            raise TypeError(f"minor must be int, got {type(self.minor).__name__}")
        _check_currency(self.currency)

    def _same_currency(self, other: "Money") -> None:
        if self.currency != other.currency:
            raise CurrencyMismatch(f"{self.currency} vs {other.currency}")

    def __add__(self, other: "Money") -> "Money":
        if not isinstance(other, Money):
            return NotImplemented
        self._same_currency(other)
        return Money(self.minor + other.minor, self.currency)

    def __sub__(self, other: "Money") -> "Money":
        if not isinstance(other, Money):
            return NotImplemented
        self._same_currency(other)
        return Money(self.minor - other.minor, self.currency)

    def __neg__(self) -> "Money":
        return Money(-self.minor, self.currency)


def convert(money: Money, rate: Decimal, to: str) -> Money:
    """Convert to the currency `to`. The only place money is rounded: once, half-even.

    `rate` is how many units of `to` one *major* unit of `money.currency` buys. It must
    be a `Decimal` (floats and ints raise TypeError) and finite and greater than zero
    (ValueError). Converting into the same currency is allowed only at rate 1 (ValueError
    otherwise). The result is in `to`'s own minor units, whatever its exponent.
    """
    if not isinstance(rate, Decimal):
        raise TypeError(f"rate must be Decimal, got {type(rate).__name__}")
    if not rate.is_finite() or rate <= 0:
        raise ValueError(f"rate must be finite and > 0, got {rate}")
    if money.currency == to and rate != 1:
        raise ValueError(f"same currency ({to}) must convert at rate 1, got {rate}")
    shift = minor_exponent(to) - minor_exponent(money.currency)
    # Enough precision that the product is exact, so quantize is the only rounding.
    with localcontext(prec=_EXACT_PRECISION):
        converted = (Decimal(money.minor) * rate).scaleb(shift)
        return Money(int(converted.quantize(Decimal(1), rounding=ROUND_HALF_EVEN)), to)
