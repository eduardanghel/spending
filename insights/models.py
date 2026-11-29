"""Derived and user-entered views: budgets, subscriptions, valuations and debt terms."""

from django.db import models
from django.db.models import Q

from spending.constraints import currency_check


class Budget(models.Model):
    """A calendar-month limit for one category. `month` is always the 1st."""

    category = models.ForeignKey(
        "ledger.Category", on_delete=models.CASCADE, related_name="budgets"
    )
    month = models.DateField(help_text="First day of the month")
    # The column keeps its first name until a later contract migration renames it.
    limit = models.BigIntegerField(db_column="limit_gbp", help_text="Minor units of `currency`")
    currency = models.CharField(max_length=3)

    class Meta:
        ordering = ["-month", "category__name"]
        constraints = [
            models.UniqueConstraint(fields=["category", "month"], name="budget_one_per_month"),
            models.CheckConstraint(condition=Q(month__day=1), name="budget_month_is_first"),
            models.CheckConstraint(condition=Q(limit__gte=0), name="budget_limit_non_negative"),
            currency_check("budget"),
        ]

    def __str__(self) -> str:
        return f"{self.category} {self.month:%Y-%m}"


class Subscription(models.Model):
    """A detected recurring series."""

    class Status(models.TextChoices):
        NEW = "new", "New"
        ACTIVE = "active", "Active"
        DISMISSED = "dismissed", "Dismissed"
        ENDED = "ended", "Ended"

    merchant = models.CharField(max_length=255)
    interval_days = models.PositiveIntegerField()
    typical_amount = models.BigIntegerField(help_text="Signed minor units")
    currency = models.CharField(max_length=3)
    last_seen = models.DateField()
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.NEW)

    class Meta:
        ordering = ["merchant"]
        constraints = [
            models.UniqueConstraint(
                fields=["merchant", "interval_days", "currency"], name="subscription_unique_series"
            ),
            models.CheckConstraint(condition=Q(interval_days__gt=0), name="subscription_interval"),
            currency_check("subscription"),
        ]

    def __str__(self) -> str:
        return f"{self.merchant} every {self.interval_days}d"


class ManualValuation(models.Model):
    """A manually entered balance, monthly, for an account with no API (a pension, say)."""

    account = models.ForeignKey(
        "connections.Account", on_delete=models.CASCADE, related_name="valuations"
    )
    as_of = models.DateField()
    amount = models.BigIntegerField(help_text="Minor units")
    currency = models.CharField(max_length=3)

    class Meta:
        ordering = ["-as_of"]
        constraints = [
            models.UniqueConstraint(fields=["account", "as_of"], name="valuation_one_per_day"),
            currency_check("manualvaluation"),
        ]

    def __str__(self) -> str:
        return f"{self.account} @ {self.as_of}"


class DebtTerms(models.Model):
    """Card or loan terms for the payoff view. APRs are percentages, e.g. 24.900."""

    account = models.OneToOneField(
        "connections.Account", on_delete=models.CASCADE, related_name="debt_terms"
    )
    apr = models.DecimalField(max_digits=6, decimal_places=3, null=True, blank=True)
    promo_apr = models.DecimalField(max_digits=6, decimal_places=3, null=True, blank=True)
    promo_ends_on = models.DateField(null=True, blank=True)
    min_payment = models.BigIntegerField(null=True, blank=True, help_text="Minor units")
    currency = models.CharField(max_length=3)

    class Meta:
        verbose_name_plural = "debt terms"
        constraints = [
            models.CheckConstraint(
                condition=(Q(apr__isnull=True) | Q(apr__gte=0))
                & (Q(promo_apr__isnull=True) | Q(promo_apr__gte=0)),
                name="debtterms_apr_non_negative",
            ),
            models.CheckConstraint(
                condition=Q(min_payment__isnull=True) | Q(min_payment__gte=0),
                name="debtterms_min_payment_non_negative",
            ),
            currency_check("debtterms"),
        ]

    def __str__(self) -> str:
        return f"Terms for {self.account}"
