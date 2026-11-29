"""Database constraints shared by the models."""

from django.db import models


def currency_check(model_name: str, field: str = "currency") -> models.CheckConstraint:
    """DB-level guard that a currency column holds three upper-case letters."""
    return models.CheckConstraint(
        condition=models.Q(**{f"{field}__regex": r"^[A-Z]{3}$"}),
        name=f"{model_name}_{field}_iso4217",
    )


def reporting_amount_checks(prefix: str) -> list[models.CheckConstraint]:
    """Guards for an `amount_reporting` + `reporting_currency` pair.

    The two are set together or not at all, so a converted amount always says which
    currency it is in, and rows converted before the reporting currency changed can be
    told apart from rows converted after.
    """
    Q = models.Q
    return [
        models.CheckConstraint(
            condition=Q(reporting_currency="") | Q(reporting_currency__regex=r"^[A-Z]{3}$"),
            name=f"{prefix}_reporting_currency_iso4217",
        ),
        models.CheckConstraint(
            condition=(Q(amount_reporting__isnull=True) & Q(reporting_currency=""))
            | (Q(amount_reporting__isnull=False) & ~Q(reporting_currency="")),
            name=f"{prefix}_reporting_set_together",
        ),
    ]
