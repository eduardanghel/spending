"""Shared helpers so every model stores money the same way.

Money is always a `BigIntegerField` of minor units (pence, cents; signed, negative
means money out) plus a `CharField(max_length=3)` ISO 4217 currency code.
FX rates are `DecimalField`. Never floats.
"""

from django.db import models

FX_RATE_DIGITS = 20
FX_RATE_DECIMALS = 10


def currency_check(model_name: str, field: str = "currency") -> models.CheckConstraint:
    """DB-level guard that a currency column holds three upper-case letters."""
    return models.CheckConstraint(
        condition=models.Q(**{f"{field}__regex": r"^[A-Z]{3}$"}),
        name=f"{model_name}_{field}_iso4217",
    )
