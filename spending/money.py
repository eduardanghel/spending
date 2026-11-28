"""Money, stored and handled one way everywhere.

Money is an `int` of minor units (pence, cents; signed, negative means money out) plus
an ISO 4217 currency code. FX rates are `Decimal`. Never floats. Models store this as a
`BigIntegerField` plus a `CharField(max_length=3)`; FX rates as `DecimalField`.

This module imports only the standard library, so the domain code can use it without
Django. Django-specific helpers live in `spending/constraints.py`.
"""

import re
from dataclasses import dataclass
from decimal import ROUND_HALF_EVEN, Decimal

FX_RATE_DIGITS = 20
FX_RATE_DECIMALS = 10

_CURRENCY_RE = re.compile(r"[A-Z]{3}")

# Only the codes whose minor unit is not 1/100. Every other valid code has exponent 2.
_EXPONENTS: dict[str, int] = {
    **dict.fromkeys(
        ("JPY", "KRW", "ISK", "CLP", "VND", "UGX", "PYG", "XAF", "XOF", "XPF", "RWF"), 0
    ),
    **dict.fromkeys(("BHD", "KWD", "JOD", "OMR", "TND", "IQD", "LYD"), 3),
}

_GBP_EXPONENT = 2


class CurrencyMismatch(ValueError):
    """Raised when arithmetic mixes two currencies."""


def _check_currency(currency: object) -> str:
    if not isinstance(currency, str):
        raise TypeError(f"currency must be str, got {type(currency).__name__}")
    if _CURRENCY_RE.fullmatch(currency) is None:
        raise ValueError(f"currency must be three upper-case ASCII letters, got {currency!r}")
    return currency


def minor_exponent(currency: str) -> int:
    """Number of decimal places between the major and minor unit (GBP 2, JPY 0, KWD 3)."""
    return _EXPONENTS.get(_check_currency(currency), 2)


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


def to_gbp(money: Money, rate_to_gbp: Decimal) -> int:
    """Convert to GBP pence. The only place money is rounded: once, half-even.

    The rate must be a `Decimal` (floats and ints raise TypeError) and finite and
    greater than zero (ValueError).
    """
    if not isinstance(rate_to_gbp, Decimal):
        raise TypeError(f"rate must be Decimal, got {type(rate_to_gbp).__name__}")
    if not rate_to_gbp.is_finite() or rate_to_gbp <= 0:
        raise ValueError(f"rate must be finite and > 0, got {rate_to_gbp}")
    scale = Decimal(10) ** (_GBP_EXPONENT - minor_exponent(money.currency))
    gbp_minor = Decimal(money.minor) * rate_to_gbp * scale
    return int(gbp_minor.quantize(Decimal(1), rounding=ROUND_HALF_EVEN))
