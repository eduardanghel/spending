"""The core ledger: transactions, how they relate, and how they're categorised."""

import re

from django.contrib.postgres.fields import ArrayField
from django.core.exceptions import ValidationError
from django.db import models, transaction
from django.db.models import F, Q

from ledger.domain.links import Leg, refund_link_errors, transfer_pair_errors
from spending.constraints import currency_check
from spending.money import FX_RATE_DECIMALS, FX_RATE_DIGITS


class FlowKind(models.TextChoices):
    SPEND = "spend", "Spend"
    INCOME = "income", "Income"
    TRANSFER = "transfer", "Transfer"
    SAVING_INVESTING = "saving_investing", "Saving / investing"
    REFUND = "refund", "Refund"
    FEE = "fee", "Fee"
    INTEREST = "interest", "Interest"
    DEBT_REPAYMENT = "debt_repayment", "Debt repayment"


class Category(models.Model):
    """Two-level tree. `is_spend=False` keeps a category out of spend totals."""

    name = models.CharField(max_length=100)
    parent = models.ForeignKey(
        "self", null=True, blank=True, on_delete=models.PROTECT, related_name="children"
    )
    is_spend = models.BooleanField(default=True)

    class Meta:
        verbose_name_plural = "categories"
        ordering = ["parent__name", "name"]
        constraints = [
            models.UniqueConstraint(fields=["parent", "name"], name="category_unique_child_name"),
            models.UniqueConstraint(
                fields=["name"], condition=Q(parent__isnull=True), name="category_unique_top_name"
            ),
            models.CheckConstraint(condition=~Q(parent=F("id")), name="category_not_own_parent"),
        ]

    def __str__(self) -> str:
        return f"{self.parent.name} / {self.name}" if self.parent else self.name

    def clean(self) -> None:
        if self.parent is not None and self.parent.parent_id is not None:
            raise ValidationError({"parent": "Categories are at most two levels deep."})
        if self.parent is not None and self.parent.is_spend != self.is_spend:
            raise ValidationError(
                {"parent": "A child category must have the same is_spend as its parent."}
            )
        if self.pk is not None and self.children.exclude(is_spend=self.is_spend).exists():
            raise ValidationError(
                {"is_spend": "Change the children's is_spend first; they disagree with this."}
            )

    def set_branch_is_spend(self, is_spend: bool) -> None:
        """Flip a top-level category and all its children together.

        `clean()` refuses a half-flipped branch from either side, so this is the one way to
        change it. Children inherit from the parent, so they can't be flipped on their own.
        """
        if self.parent_id is not None:
            raise ValueError("Children inherit is_spend from their parent; flip the parent.")
        with transaction.atomic():
            self.children.update(is_spend=is_spend)
            self.is_spend = is_spend
            self.save(update_fields=["is_spend"])


class Trip(models.Model):
    """Auto-created from foreign spend; editable in the app. `end` is null while open."""

    name = models.CharField(max_length=100)
    start = models.DateField()
    end = models.DateField(null=True, blank=True)
    countries = ArrayField(models.CharField(max_length=2), default=list, blank=True)

    class Meta:
        ordering = ["-start"]
        constraints = [
            models.CheckConstraint(
                condition=Q(end__isnull=True) | Q(end__gte=F("start")), name="trip_end_after_start"
            ),
        ]

    def __str__(self) -> str:
        return self.name


class FxRate(models.Model):
    """Daily ECB reference rate: 1 unit of `currency` = `rate_to_gbp` GBP."""

    date = models.DateField()
    currency = models.CharField(max_length=3)
    rate_to_gbp = models.DecimalField(max_digits=FX_RATE_DIGITS, decimal_places=FX_RATE_DECIMALS)

    class Meta:
        ordering = ["-date", "currency"]
        constraints = [
            models.UniqueConstraint(fields=["date", "currency"], name="fxrate_one_per_day"),
            models.CheckConstraint(condition=Q(rate_to_gbp__gt=0), name="fxrate_positive"),
            currency_check("fxrate"),
        ]

    def __str__(self) -> str:
        return f"{self.currency} {self.date}: {self.rate_to_gbp}"


class Transaction(models.Model):
    """Core table. `amount` is signed minor units in `currency`; negative is money out."""

    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        BOOKED = "booked", "Booked"

    class ReviewReason(models.TextChoices):
        TRANSFER_AMBIGUOUS = "transfer_ambiguous", "Transfer ambiguous"
        TRANSFER_UNMATCHED = "transfer_unmatched", "Transfer unmatched"

    class FxSource(models.TextChoices):
        NONE = "none", "Already GBP"
        ECB = "ecb", "ECB reference rate"
        CARD = "card", "Card scheme rate"

    account = models.ForeignKey(
        "connections.Account", on_delete=models.PROTECT, related_name="transactions"
    )
    # NULL, not "", means "no provider id" so the partial unique index skips it.
    external_id = models.CharField(  # noqa: DJ001
        max_length=255, null=True, blank=True, help_text="Provider transaction id, if any"
    )
    dedupe_hash = models.CharField(max_length=64)
    booked_on = models.DateField()
    value_on = models.DateField(null=True, blank=True)
    amount = models.BigIntegerField(help_text="Signed minor units")
    currency = models.CharField(max_length=3)
    amount_gbp = models.BigIntegerField(null=True, blank=True, help_text="Signed pence")
    fx_rate = models.DecimalField(
        max_digits=FX_RATE_DIGITS, decimal_places=FX_RATE_DECIMALS, null=True, blank=True
    )
    fx_source = models.CharField(max_length=10, choices=FxSource.choices, blank=True)
    merchant = models.CharField(max_length=255, blank=True)
    description = models.TextField(blank=True)
    country = models.CharField(max_length=2, blank=True, help_text="ISO 3166-1 alpha-2")
    mcc = models.CharField(max_length=4, blank=True)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.BOOKED)
    flow_kind = models.CharField(max_length=20, choices=FlowKind.choices, blank=True)
    category = models.ForeignKey(
        Category, null=True, blank=True, on_delete=models.SET_NULL, related_name="transactions"
    )
    trip = models.ForeignKey(
        Trip, null=True, blank=True, on_delete=models.SET_NULL, related_name="transactions"
    )
    needs_review = models.BooleanField(default=False)
    review_reason = models.CharField(
        max_length=30, choices=ReviewReason.choices, blank=True, default="", db_default=""
    )
    flow_kind_locked = models.BooleanField(default=False, db_default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-booked_on", "-id"]
        indexes = [
            models.Index(fields=["account", "booked_on"], name="txn_account_booked_on"),
            models.Index(
                fields=["needs_review"], condition=Q(needs_review=True), name="txn_needs_review"
            ),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["account", "external_id"],
                condition=Q(external_id__isnull=False),
                name="txn_unique_external_id",
            ),
            models.UniqueConstraint(fields=["account", "dedupe_hash"], name="txn_unique_dedupe"),
            models.CheckConstraint(
                condition=Q(external_id__isnull=True) | ~Q(external_id=""),
                name="txn_external_id_null_not_empty",
            ),
            models.CheckConstraint(condition=~Q(dedupe_hash=""), name="txn_dedupe_hash_not_empty"),
            models.CheckConstraint(
                condition=Q(fx_rate__isnull=True) | Q(fx_rate__gt=0), name="txn_fx_rate_positive"
            ),
            currency_check("transaction"),
            models.CheckConstraint(
                condition=~Q(currency="GBP")
                | (
                    (Q(amount_gbp__isnull=True) | Q(amount_gbp=F("amount")))
                    & Q(fx_source__in=["", "none"])
                    & Q(fx_rate__isnull=True)
                ),
                name="txn_gbp_amount_matches",
            ),
            models.CheckConstraint(
                condition=~Q(fx_source="none") | Q(currency="GBP"),
                name="txn_fx_source_none_is_gbp",
            ),
            models.CheckConstraint(
                condition=Q(currency="GBP")
                | Q(amount_gbp__isnull=True)
                | (Q(fx_rate__isnull=False) & Q(fx_source__in=["ecb", "card"])),
                name="txn_converted_has_rate",
            ),
            models.CheckConstraint(
                condition=Q(amount_gbp__isnull=True)
                | Q(amount_gbp=0)
                | (Q(amount__gt=0) & Q(amount_gbp__gt=0))
                | (Q(amount__lt=0) & Q(amount_gbp__lt=0)),
                name="txn_gbp_sign_matches",
            ),
            models.CheckConstraint(
                condition=Q(country="") | Q(country__regex=r"^[A-Z]{2}$"),
                name="txn_country_iso3166",
            ),
        ]

    def __str__(self) -> str:
        # Deliberately no merchant/amount: str() ends up in logs.
        return f"Transaction {self.pk} on {self.booked_on}"


class TransferPair(models.Model):
    """Both legs of a transfer or card repayment. Each leg is in at most one pair."""

    class Method(models.TextChoices):
        AUTO = "auto", "Auto"
        MANUAL = "manual", "Manual"

    out_txn = models.OneToOneField(
        Transaction, on_delete=models.CASCADE, related_name="transfer_out"
    )
    in_txn = models.OneToOneField(Transaction, on_delete=models.CASCADE, related_name="transfer_in")
    confidence = models.DecimalField(max_digits=4, decimal_places=3)
    method = models.CharField(max_length=10, choices=Method.choices)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=~Q(out_txn=F("in_txn")), name="transferpair_distinct_legs"
            ),
            models.CheckConstraint(
                condition=Q(confidence__gte=0) & Q(confidence__lte=1),
                name="transferpair_confidence_0_1",
            ),
        ]

    def __str__(self) -> str:
        return f"Transfer {self.out_txn_id} -> {self.in_txn_id}"

    def clean(self) -> None:
        if self.out_txn_id is None or self.in_txn_id is None:
            return  # field validation reports the missing leg
        out, into = self.out_txn, self.in_txn
        errors = transfer_pair_errors(
            Leg(out.account_id, out.amount), Leg(into.account_id, into.amount)
        )
        if errors:
            raise ValidationError(errors)


class RefundLink(models.Model):
    """A credit linked to its original purchase. One purchase may have several refunds."""

    refund_txn = models.OneToOneField(
        Transaction, on_delete=models.CASCADE, related_name="refund_of"
    )
    original_txn = models.ForeignKey(Transaction, on_delete=models.CASCADE, related_name="refunds")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=~Q(refund_txn=F("original_txn")), name="refundlink_distinct_txns"
            ),
        ]

    def __str__(self) -> str:
        return f"Refund {self.refund_txn_id} of {self.original_txn_id}"

    def clean(self) -> None:
        if self.refund_txn_id is None or self.original_txn_id is None:
            return  # field validation reports the missing leg
        refund, original = self.refund_txn, self.original_txn
        errors = refund_link_errors(
            Leg(refund.account_id, refund.amount), Leg(original.account_id, original.amount)
        )
        if errors:
            raise ValidationError(errors)


class Rule(models.Model):
    """Deterministic categorisation. All non-empty `match_*` must hit; highest priority wins."""

    class Source(models.TextChoices):
        MANUAL = "manual", "Manual"
        LEARNED = "learned", "Learned"

    match_merchant_regex = models.CharField(max_length=255, blank=True)
    match_account = models.ForeignKey(
        "connections.Account", null=True, blank=True, on_delete=models.CASCADE, related_name="+"
    )
    match_amount_min = models.BigIntegerField(
        null=True, blank=True, help_text="Signed minor units, inclusive"
    )
    match_amount_max = models.BigIntegerField(
        null=True, blank=True, help_text="Signed minor units, inclusive"
    )
    set_category = models.ForeignKey(
        Category, null=True, blank=True, on_delete=models.CASCADE, related_name="rules"
    )
    set_flow_kind = models.CharField(max_length=20, choices=FlowKind.choices, blank=True)
    priority = models.IntegerField(default=0)
    source = models.CharField(max_length=10, choices=Source.choices, default=Source.MANUAL)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-priority", "id"]
        constraints = [
            models.CheckConstraint(
                condition=Q(match_amount_min__isnull=True)
                | Q(match_amount_max__isnull=True)
                | Q(match_amount_min__lte=F("match_amount_max")),
                name="rule_amount_range_ordered",
            ),
            models.CheckConstraint(
                condition=Q(set_category__isnull=False) | ~Q(set_flow_kind=""),
                name="rule_sets_something",
            ),
            models.CheckConstraint(
                condition=~Q(match_merchant_regex="")
                | Q(match_account__isnull=False)
                | Q(match_amount_min__isnull=False)
                | Q(match_amount_max__isnull=False),
                name="rule_matches_something",
            ),
        ]

    def __str__(self) -> str:
        return f"Rule {self.pk} (priority {self.priority})"

    def clean(self) -> None:
        if self.match_merchant_regex:
            try:
                re.compile(self.match_merchant_regex)
            except re.error as exc:
                raise ValidationError({"match_merchant_regex": f"Invalid regex: {exc}"}) from exc
