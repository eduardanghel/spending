"""Database constraints shared by the models."""

from django.db import models


def currency_check(model_name: str, field: str = "currency") -> models.CheckConstraint:
    """DB-level guard that a currency column holds three upper-case letters."""
    return models.CheckConstraint(
        condition=models.Q(**{f"{field}__regex": r"^[A-Z]{3}$"}),
        name=f"{model_name}_{field}_iso4217",
    )
