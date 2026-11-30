"""The core ledger: transactions, how they relate, and how they're categorised."""

import re
from typing import Any

from django.contrib.postgres.fields import ArrayField
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import F, Q

from ledger.domain.country import country_code
from ledger.domain.hints import FlowHint
from ledger.domain.links import Leg, refund_link_errors, transfer_pair_errors
from ledger.domain.rules import fold
from spending.constraints import currency_check, reporting_amount_checks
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
    """Two-level tree. `is_spend=False` keeps a category out of spend totals.

    The depth rule and the rule that a child shares its parent's `is_spend` are also
    database triggers (migrations 0012 and 0014), so writes that skip `clean()` can't break
    them either. `manage.py category_check` reports rows from before the triggers that do."""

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
        if self.parent is not None and self.pk is not None and self.children.exists():
            raise ValidationError({"parent": "A category with children can't have a parent."})
        if self.parent is not None and self.parent.is_spend != self.is_spend:
            raise ValidationError(
                {"parent": "A child category must have the same is_spend as its parent."}
            )
        if self.pk is not None and self.children.exclude(is_spend=self.is_spend).exists():
            raise ValidationError(
                {"is_spend": "Its children disagree; flip the whole branch with a branch action."}
            )

    def set_branch_is_spend(self, is_spend: bool) -> None:
        """Flip a top-level category and all its children together.

        `clean()` and the database (migration 0014) refuse a half-flipped branch from either
        side, so this is the one way to change it. It is one UPDATE because the database
        checks once the statement is done, and only the whole branch agrees with itself.
        Children inherit from the parent, so they can't be flipped on their own.
        """
        if self.parent_id is not None:
            raise ValueError("Children inherit is_spend from their parent; flip the parent.")
        Category.objects.filter(Q(pk=self.pk) | Q(parent_id=self.pk)).update(is_spend=is_spend)
        self.is_spend = is_spend


class Trip(models.Model):
    """Auto-created from foreign spend; editable in the app. `end` is null while open."""

    class Source(models.TextChoices):
        AUTO = "auto", "Auto"
        MANUAL = "manual", "Manual"

    name = models.CharField(max_length=100)
    start = models.DateField()
    end = models.DateField(null=True, blank=True)
    countries = ArrayField(models.CharField(max_length=2), default=list, blank=True)
    # The trips stage owns auto trips and creates them as such. One made by hand, or one
    # from before this column existed, is manual and never deleted by the stage.
    source = models.CharField(
        max_length=10, choices=Source.choices, default=Source.MANUAL, db_default=Source.MANUAL
    )
    auto_name = models.CharField(max_length=100, blank=True, default="", db_default="")
    # Set when Eddie renames the trip; the stage then keeps his name.
    name_edited = models.BooleanField(default=False, db_default=False)

    class Meta:
        ordering = ["-start"]
        constraints = [
            models.CheckConstraint(
                condition=Q(end__isnull=True) | Q(end__gte=F("start")), name="trip_end_after_start"
            ),
        ]

    def __str__(self) -> str:
        return self.name


class Residence(models.Model):
    """The home country from `since` on. Entered by hand in the admin, never seeded."""

    country = models.CharField(max_length=2, help_text="ISO 3166-1 alpha-2")
    since = models.DateField(unique=True)

    class Meta:
        ordering = ["since"]
        constraints = [
            models.CheckConstraint(
                condition=Q(country__regex=r"^[A-Z]{2}$"), name="residence_country_iso3166"
            ),
        ]

    def __str__(self) -> str:
        return f"{self.country} since {self.since}"

    def clean(self) -> None:
        if country_code(self.country) != self.country:
            raise ValidationError({"country": "Use an ISO 3166-1 alpha-2 code, such as GB."})


class FxRate(models.Model):
    """Daily reference rate: one major unit of `currency` buys `rate` of `quote_currency`."""

    date = models.DateField()
    currency = models.CharField(max_length=3)
    quote_currency = models.CharField(max_length=3)
    # The column keeps its first name until a later contract migration renames it.
    rate = models.DecimalField(
        max_digits=FX_RATE_DIGITS, decimal_places=FX_RATE_DECIMALS, db_column="rate_to_gbp"
    )

    class Meta:
        ordering = ["-date", "currency"]
        constraints = [
            models.UniqueConstraint(
                fields=["date", "currency", "quote_currency"], name="fxrate_one_per_pair_per_day"
            ),
            models.CheckConstraint(condition=Q(rate__gt=0), name="fxrate_positive"),
            models.CheckConstraint(
                condition=~Q(currency=F("quote_currency")), name="fxrate_two_currencies"
            ),
            currency_check("fxrate"),
            currency_check("fxrate", "quote_currency"),
        ]

    def __str__(self) -> str:
        return f"{self.currency}/{self.quote_currency} {self.date}: {self.rate}"


class Transaction(models.Model):
    """Core table. `amount` is signed minor units in `currency`; negative is money out."""

    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        BOOKED = "booked", "Booked"

    class ReviewReason(models.TextChoices):
        TRANSFER_AMBIGUOUS = "transfer_ambiguous", "Transfer ambiguous"
        TRANSFER_UNMATCHED = "transfer_unmatched", "Transfer unmatched"

    class CategorySource(models.TextChoices):
        NONE = "", "Not yet categorised"
        RULE = "rule", "Rule"
        MODEL = "model", "Model"
        MANUAL = "manual", "Manual"
        REFUND = "refund", "Refund"

    class FxSource(models.TextChoices):
        NONE = "none", "Already in the reporting currency"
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
    # What the purchase cost in its own currency, when that isn't the account's. Both or
    # neither; only some statement files carry it.
    original_amount = models.BigIntegerField(
        null=True, blank=True, help_text="Signed minor units, in original_currency"
    )
    original_currency = models.CharField(max_length=3, blank=True, default="", db_default="")
    # The amount in `reporting_currency`, the setting's value when the FX stage ran. The
    # column keeps its first name until a later contract migration renames it.
    amount_reporting = models.BigIntegerField(
        null=True, blank=True, db_column="amount_gbp", help_text="Signed minor units"
    )
    reporting_currency = models.CharField(max_length=3, blank=True, default="", db_default="")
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
    category_source = models.CharField(
        max_length=10, choices=CategorySource.choices, blank=True, default="", db_default=""
    )
    category_rule = models.ForeignKey(
        "ledger.Rule", null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    # The model's low-confidence guess, shown in the inbox. `category` stays empty.
    category_suggestion = models.ForeignKey(
        Category, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    category_confidence = models.DecimalField(max_digits=4, decimal_places=3, null=True, blank=True)
    category_review = models.BooleanField(default=False, db_default=False)
    # Model calls that failed for this row, which caps retries.
    category_attempts = models.PositiveSmallIntegerField(default=0, db_default=0)
    trip = models.ForeignKey(
        Trip, null=True, blank=True, on_delete=models.SET_NULL, related_name="transactions"
    )
    needs_review = models.BooleanField(default=False)
    review_reason = models.CharField(
        max_length=30, choices=ReviewReason.choices, blank=True, default="", db_default=""
    )
    flow_kind_locked = models.BooleanField(default=False, db_default=False)
    # Set when Eddie puts a row on a trip (or off one) by hand; the trips stage skips it.
    trip_locked = models.BooleanField(default=False, db_default=False)
    # What the provider's own type field says (see connections.domain.hints). Normalise owns it.
    flow_hint = models.CharField(
        max_length=20,
        choices=[(h.value, h.value.capitalize()) for h in FlowHint],
        blank=True,
        default="",
        db_default="",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-booked_on", "-id"]
        indexes = [
            models.Index(fields=["account", "booked_on"], name="txn_account_booked_on"),
            models.Index(
                fields=["needs_review"], condition=Q(needs_review=True), name="txn_needs_review"
            ),
            models.Index(
                fields=["category_review"],
                condition=Q(category_review=True),
                name="txn_category_review",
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
                condition=Q(category_confidence__isnull=True)
                | (Q(category_confidence__gte=0) & Q(category_confidence__lte=1)),
                name="txn_confidence_0_1",
            ),
            models.CheckConstraint(
                condition=Q(fx_rate__isnull=True) | Q(fx_rate__gt=0), name="txn_fx_rate_positive"
            ),
            currency_check("transaction"),
            *reporting_amount_checks("txn"),
            models.CheckConstraint(
                condition=~Q(currency=F("reporting_currency"))
                | (
                    Q(amount_reporting=F("amount"))
                    & Q(fx_source__in=["", "none"])
                    & Q(fx_rate__isnull=True)
                ),
                name="txn_same_currency_not_converted",
            ),
            models.CheckConstraint(
                condition=~Q(fx_source="none") | Q(currency=F("reporting_currency")),
                name="txn_fx_source_none_is_same_currency",
            ),
            models.CheckConstraint(
                condition=Q(amount_reporting__isnull=False)
                | (Q(fx_rate__isnull=True) & Q(fx_source="")),
                name="txn_unconverted_has_no_rate",
            ),
            models.CheckConstraint(
                condition=Q(currency=F("reporting_currency"))
                | Q(amount_reporting__isnull=True)
                | (Q(fx_rate__isnull=False) & Q(fx_source__in=["ecb", "card"])),
                name="txn_converted_has_rate",
            ),
            models.CheckConstraint(
                condition=Q(amount_reporting__isnull=True)
                | Q(amount_reporting=0)
                | (Q(amount__gt=0) & Q(amount_reporting__gt=0))
                | (Q(amount__lt=0) & Q(amount_reporting__lt=0)),
                name="txn_reporting_sign_matches",
            ),
            models.CheckConstraint(
                condition=Q(original_currency="") | Q(original_currency__regex=r"^[A-Z]{3}$"),
                name="txn_original_currency_iso4217",
            ),
            models.CheckConstraint(
                condition=(Q(original_amount__isnull=True) & Q(original_currency=""))
                | (Q(original_amount__isnull=False) & ~Q(original_currency="")),
                name="txn_original_both_or_neither",
            ),
            models.CheckConstraint(
                condition=~Q(original_currency=F("currency")), name="txn_original_differs"
            ),
            models.CheckConstraint(
                condition=Q(original_amount__isnull=True)
                | Q(original_amount=0)
                | (Q(amount__gt=0) & Q(original_amount__gt=0))
                | (Q(amount__lt=0) & Q(original_amount__lt=0)),
                name="txn_original_same_sign",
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
        out = Transaction.objects.filter(pk=self.out_txn_id).first()
        into = Transaction.objects.filter(pk=self.in_txn_id).first()
        if out is None or into is None:
            raise ValidationError(
                {
                    field: "This transaction does not exist."
                    for field, row in (("out_txn", out), ("in_txn", into))
                    if row is None
                }
            )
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
    # "auto" links belong to the refunds stage, which makes, moves and drops them. It never
    # makes or drops a "manual" one (the admin), but both kinds of refund take a copy of
    # their purchase's category, from the stage and from any edit to the purchase.
    method = models.CharField(
        max_length=10,
        choices=TransferPair.Method.choices,
        default=TransferPair.Method.MANUAL,
        db_default=TransferPair.Method.MANUAL,
    )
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
        refund = Transaction.objects.filter(pk=self.refund_txn_id).first()
        original = Transaction.objects.filter(pk=self.original_txn_id).first()
        if refund is None or original is None:
            raise ValidationError(
                {
                    field: "This transaction does not exist."
                    for field, row in (("refund_txn", refund), ("original_txn", original))
                    if row is None
                }
            )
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
    # A learned rule matches the merchant exactly, after case and space folding.
    match_merchant_exact = models.CharField(max_length=255, blank=True, default="", db_default="")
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
    # How many manual choices a learned rule has been built from.
    confirmations = models.PositiveIntegerField(default=0, db_default=0)
    # A learned rule's challenger: a different category chosen once. A second choice of it
    # in a row switches the rule (ledger.domain.learning).
    pending_category = models.ForeignKey(
        Category, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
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
                | ~Q(match_merchant_exact="")
                | Q(match_account__isnull=False)
                | Q(match_amount_min__isnull=False)
                | Q(match_amount_max__isnull=False),
                name="rule_matches_something",
            ),
            models.UniqueConstraint(
                fields=["match_merchant_exact"],
                condition=Q(source="learned"),
                name="rule_one_learned_per_merchant",
            ),
        ]

    def __str__(self) -> str:
        return f"Rule {self.pk} (priority {self.priority})"

    def save(self, *args: Any, **kwargs: Any) -> None:
        # With `update_fields` that leave out `match_merchant_exact`, the folded value
        # changes only this instance, not the row. The review service saves that way, but
        # it finds the rule by its folded merchant, so the row holds it folded already. A
        # caller saving a rule that may be unfolded must include the field.
        self._fold_learned()
        super().save(*args, **kwargs)

    def clean(self) -> None:
        # Folded before the admin checks constraints, so a clash is a form error.
        self._fold_learned()
        if self.match_merchant_regex:
            try:
                re.compile(self.match_merchant_regex)
            except re.error as exc:
                raise ValidationError({"match_merchant_regex": f"Invalid regex: {exc}"}) from exc

    def _fold_learned(self) -> None:
        """Store a learned rule's merchant folded, as the review service looks it up.

        Unfolded, the service would miss the rule and create a second one for the merchant.
        Manual rules keep the text as typed; the stage folds it when matching.
        """
        if self.source == self.Source.LEARNED:
            self.match_merchant_exact = fold(self.match_merchant_exact)
