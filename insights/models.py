"""Derived and user-entered views: budgets, subscriptions, valuations and debt terms."""

from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import Q

from connections.models import Account, ConnectorType
from insights.domain.debt import Terms
from spending.constraints import currency_check
from spending.validators import validate_currency_code


class Budget(models.Model):
    """A calendar-month limit for one category. `month` is always the 1st.

    A row with no `limit` is not a budget. It only marks its month as edited: a month with
    no rows of its own inherits the previous month's limits, so when an edit removes every
    limit, these rows keep the removal from being undone (see `set_budgets`). Anything that
    reads limits must skip them; `selectors.budget_limits` does.
    """

    category = models.ForeignKey(
        "ledger.Category", on_delete=models.CASCADE, related_name="budgets"
    )
    month = models.DateField(help_text="First day of the month")
    # The column keeps its first name until a later contract migration renames it.
    limit = models.BigIntegerField(
        db_column="limit_gbp",
        null=True,
        help_text="Minor units. Empty: removed.",
    )
    currency = models.CharField(max_length=3, validators=[validate_currency_code])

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
    typical_amount = models.BigIntegerField(help_text="Minor units, positive: the charge's size")
    currency = models.CharField(max_length=3, validators=[validate_currency_code])
    last_seen = models.DateField()
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.NEW)
    account = models.ForeignKey(
        "connections.Account",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="subscriptions",
    )
    first_seen = models.DateField(null=True, blank=True)
    previous_amount = models.BigIntegerField(
        null=True, blank=True, help_text="Minor units, positive: the size before a price rise"
    )
    price_rise_on = models.DateField(null=True, blank=True)
    price_rise_pending = models.BooleanField(default=False, db_default=False)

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
    amount = models.BigIntegerField(
        help_text=(
            "Minor units. Card and loan values are stored as money owed, so their "
            "snapshots are negative whatever sign is entered."
        )
    )
    currency = models.CharField(max_length=3, validators=[validate_currency_code])

    class Meta:
        ordering = ["-as_of"]
        constraints = [
            models.UniqueConstraint(fields=["account", "as_of"], name="valuation_one_per_day"),
            currency_check("manualvaluation"),
        ]

    def __str__(self) -> str:
        return f"{self.account} @ {self.as_of}"

    def clean(self) -> None:
        super().clean()
        if self.account_id is None:
            return  # the field's own required check reports it
        errors: dict[str, str] = {}
        account = self.account
        if account.connection.institution.connector_type != ConnectorType.MANUAL:
            errors["account"] = (
                "Only accounts on a manual connection take valuations. "
                "Other accounts get their balances from their own connector or import."
            )
        if self.currency and self.currency != account.currency:
            errors["currency"] = f"The account is in {account.currency}, so the valuation must be."
        if errors:
            raise ValidationError(errors)


class DebtTerms(models.Model):
    """Card or loan terms for the payoff view. APRs are percentages, e.g. 24.900."""

    account = models.OneToOneField(
        "connections.Account", on_delete=models.CASCADE, related_name="debt_terms"
    )
    apr = models.DecimalField(max_digits=6, decimal_places=3, null=True, blank=True)
    promo_apr = models.DecimalField(max_digits=6, decimal_places=3, null=True, blank=True)
    promo_ends_on = models.DateField(null=True, blank=True)
    min_payment = models.BigIntegerField(null=True, blank=True, help_text="Minor units")
    currency = models.CharField(max_length=3, validators=[validate_currency_code])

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

    def as_terms(self) -> Terms:
        return Terms(self.apr, self.promo_apr, self.promo_ends_on, self.min_payment)

    def clean(self) -> None:
        super().clean()
        errors: dict[str, str] = {}
        if self.promo_apr is not None and self.promo_ends_on is None:
            errors["promo_ends_on"] = "Say when the promo rate ends."
        if self.promo_ends_on is not None and self.promo_apr is None:
            errors["promo_apr"] = "Give the promo rate that ends on that date."
        if self.account_id is None:
            if errors:
                raise ValidationError(errors)
            return  # the field's own required check reports it
        account = self.account
        if account.type not in (Account.Type.CARD, Account.Type.LOAN):
            errors["account"] = "Debt terms only apply to card and loan accounts."
        if self.currency and self.currency != account.currency:
            errors["currency"] = f"The account is in {account.currency}, so the terms must be."
        if errors:
            raise ValidationError(errors)
