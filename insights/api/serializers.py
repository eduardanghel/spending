"""Wire shapes for the summary, widget and spending breakdown. Money is always
`{amount, currency}`."""

from typing import Any

from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers

from insights.selectors import BudgetReport, DebtLine, SummaryReport
from ledger.selectors import BREAKDOWNS, SpendBreakdown
from ledger.services.review import SETTABLE_KINDS
from spending.api import MoneyField, MoneyMapField


class CategoryRef(serializers.Serializer[Any]):
    id = serializers.IntegerField(allow_null=True)
    name = serializers.CharField()


class TopCategorySerializer(serializers.Serializer[Any]):
    id = serializers.IntegerField(allow_null=True)
    name = serializers.CharField()
    spend = MoneyField("spend", "currency")


class BudgetSerializer(serializers.Serializer[Any]):
    category = CategoryRef()
    limit = MoneyField("limit", "limit_currency")
    spent = MoneyField("spent", "spent_currency")
    percent = serializers.IntegerField(allow_null=True)
    status = serializers.ChoiceField(choices=["ok", "currency_mismatch"])


class SummarySerializer(serializers.Serializer[Any]):
    month = serializers.SerializerMethodField()
    currency = serializers.CharField()
    spend = MoneyField("spend", "currency")
    income = MoneyField("income", "currency")
    previous_spend_to_date = MoneyField("previous_spend_to_date", "currency")
    moved = MoneyMapField()
    saved = MoneyField("saved", "currency")
    top_categories = TopCategorySerializer(many=True)
    budgets = BudgetSerializer(many=True)
    unconverted = serializers.IntegerField()
    pending_excluded = serializers.IntegerField()
    uncategorised = serializers.IntegerField()
    review_count = serializers.IntegerField()

    def get_month(self, obj: SummaryReport) -> str:
        return obj.month.strftime("%Y-%m")


class WidgetSerializer(serializers.Serializer[Any]):
    month_spend = MoneyField("month_spend", "currency")
    budget_percent = serializers.IntegerField(allow_null=True)
    top_categories = TopCategorySerializer(many=True)


class BudgetLineSerializer(serializers.Serializer[Any]):
    category = CategoryRef()
    limit = MoneyField("limit", "limit_currency")
    spent = MoneyField("spent", "spent_currency")
    percent = serializers.IntegerField(allow_null=True)
    status = serializers.ChoiceField(choices=["ok", "currency_mismatch", "unbudgeted"])


class BudgetsSerializer(serializers.Serializer[Any]):
    month = serializers.SerializerMethodField()
    currency = serializers.CharField()
    lines = BudgetLineSerializer(many=True)
    unconverted = serializers.IntegerField()
    pending_excluded = serializers.IntegerField()

    def get_month(self, obj: BudgetReport) -> str:
        return obj.month.strftime("%Y-%m")


class ReviewItemSerializer(serializers.Serializer[Any]):
    id = serializers.CharField()
    kind = serializers.CharField()
    created = serializers.DateField()
    transaction_id = serializers.IntegerField(allow_null=True)
    subscription_id = serializers.IntegerField(allow_null=True)
    merchant = serializers.CharField()
    amount = MoneyField("amount", "currency")
    amount_reporting = MoneyField(
        "amount_reporting",
        "reporting_currency",
        help_text="The amount in the reporting currency; null when there is no rate yet.",
    )
    suggestion_id = serializers.IntegerField(allow_null=True)
    confidence = serializers.DecimalField(
        max_digits=4, decimal_places=3, allow_null=True, coerce_to_string=True
    )


class ReviewPageSerializer(serializers.Serializer[Any]):
    count = serializers.IntegerField()
    unconverted = serializers.IntegerField(
        help_text="Items in the whole inbox with no reporting-currency amount yet."
    )
    next = serializers.URLField(allow_null=True)
    results = ReviewItemSerializer(many=True)


class NetWorthPointSerializer(serializers.Serializer[Any]):
    day = serializers.DateField()
    total = MoneyField("total", "currency")
    unconverted = serializers.IntegerField()


class NetWorthLatestSerializer(serializers.Serializer[Any]):
    day = serializers.DateField()
    by_group = MoneyMapField()
    by_country = MoneyMapField()
    unconverted = serializers.IntegerField()


class NetWorthSerializer(serializers.Serializer[Any]):
    currency = serializers.CharField()
    series = NetWorthPointSerializer(many=True)
    latest = NetWorthLatestSerializer(allow_null=True)


class DebtTermsSerializer(serializers.Serializer[Any]):
    apr = serializers.DecimalField(
        max_digits=6, decimal_places=3, allow_null=True, coerce_to_string=True
    )
    promo_apr = serializers.DecimalField(
        max_digits=6, decimal_places=3, allow_null=True, coerce_to_string=True
    )
    promo_ends_on = serializers.DateField(allow_null=True)
    min_payment = MoneyField("min_payment", "currency")
    min_payment_reporting = MoneyField("min_payment_reporting", "reporting_currency")


class DebtProjectionSerializer(serializers.Serializer[Any]):
    payoff_on = serializers.DateField(allow_null=True)
    months = serializers.IntegerField(allow_null=True)
    balance_at_promo_end = MoneyField("balance_at_promo_end", "currency")
    total_interest = MoneyField("total_interest", "currency")
    balance_at_promo_end_reporting = MoneyField(
        "balance_at_promo_end_reporting", "reporting_currency"
    )
    total_interest_reporting = MoneyField("total_interest_reporting", "reporting_currency")


class DebtSerializer(serializers.Serializer[Any]):
    account_id = serializers.IntegerField()
    name = serializers.CharField()
    owed = MoneyField("owed", "currency")
    owed_reporting = MoneyField("owed_reporting", "reporting_currency")
    terms = serializers.SerializerMethodField()
    monthly_payment = MoneyField("monthly_payment", "currency")
    monthly_payment_reporting = MoneyField("monthly_payment_reporting", "reporting_currency")
    projection = serializers.SerializerMethodField()
    promo_warning = serializers.BooleanField()
    unconverted = serializers.IntegerField(
        help_text="How many of this line's amounts have no reporting-currency value yet."
    )

    @extend_schema_field(DebtTermsSerializer(allow_null=True))
    def get_terms(self, obj: DebtLine) -> dict[str, Any] | None:
        if obj.terms is None:
            return None
        return DebtTermsSerializer(_WithLine(obj.terms, obj)).data

    @extend_schema_field(DebtProjectionSerializer(allow_null=True))
    def get_projection(self, obj: DebtLine) -> dict[str, Any] | None:
        if obj.projection is None:
            return None
        return DebtProjectionSerializer(_WithLine(obj.projection, obj)).data


class _WithLine:
    """Lends a nested dataclass its debt line's currencies and reporting amounts, so
    MoneyField can read them beside the dataclass's own fields. Only those names come from
    the line, so a misspelt field fails rather than showing a line-level value."""

    def __init__(self, inner: object, line: DebtLine) -> None:
        self._inner = inner
        self._line = line

    def __getattr__(self, name: str) -> Any:
        if name in {"currency", "reporting_currency"} or name.endswith("_reporting"):
            return getattr(self._line, name)
        return getattr(self._inner, name)


class SubscriptionSerializer(serializers.Serializer[Any]):
    id = serializers.IntegerField()
    merchant = serializers.CharField()
    interval_days = serializers.IntegerField()
    typical = MoneyField("typical_amount", "currency")
    last_seen = serializers.DateField()
    status = serializers.ChoiceField(choices=["new", "active", "dismissed", "ended"])
    price_rise_pending = serializers.BooleanField()
    monthly_equivalent = MoneyField(
        "monthly_equivalent",
        "currency",
        help_text="Approximate: typical amount x 30 / interval_days, rounded down (30-day month).",
    )
    typical_reporting = MoneyField(
        "typical_reporting",
        "reporting_currency",
        help_text="The typical amount in the reporting currency at the current rate; null "
        "when there is no rate.",
    )
    monthly_equivalent_reporting = MoneyField(
        "monthly_equivalent_reporting",
        "reporting_currency",
        help_text="The monthly equivalent in the reporting currency at the current rate; null "
        "when there is no rate.",
    )
    unconverted = serializers.IntegerField(
        help_text="How many of this line's amounts have no reporting-currency value yet."
    )


class SpendGroupSerializer(serializers.Serializer[Any]):
    key = serializers.CharField(
        allow_blank=True, help_text='Folded merchant or ISO country code; "" when not known.'
    )
    name = serializers.CharField(allow_blank=True, help_text="How to show the group.")
    spend = MoneyField("spend", "currency")
    count = serializers.IntegerField(help_text="Rows that added to this group's spend.")


class SpendingSerializer(serializers.Serializer[Any]):
    month = serializers.SerializerMethodField()
    by = serializers.ChoiceField(choices=list(BREAKDOWNS))
    currency = serializers.CharField()
    total = MoneyField("total", "currency")
    unconverted = serializers.IntegerField()
    groups = SpendGroupSerializer(many=True)

    def get_month(self, obj: SpendBreakdown) -> str:
        return obj.month.strftime("%Y-%m")


_INT64 = 2**63


class ReviewResolveSerializer(serializers.Serializer[Any]):
    """The body of a resolve. Which other keys it takes depends on the action, and the
    service refuses a key the action doesn't take. The view validates the body with this
    first, so each field's bounds and the `kind` choices are enforced here, while the
    service checks the rest."""

    action = serializers.CharField(
        max_length=30,
        help_text="For a `txn:` item: set_category, pair_with or set_kind. For a `sub:` "
        "item: confirm or dismiss, which take nothing else.",
    )
    category_id = serializers.IntegerField(
        required=False,
        min_value=1,
        max_value=_INT64 - 1,
        help_text="set_category only, and required there: the category to give the row.",
    )
    apply_to_similar = serializers.BooleanField(
        required=False,
        help_text="set_category only: also give the category to other rows from the same "
        "merchant, except ones categorised by hand. Defaults to false.",
    )
    other_id = serializers.IntegerField(
        required=False,
        min_value=1,
        max_value=_INT64 - 1,
        help_text="pair_with only, and required there: the transaction that is the "
        "transfer's other leg.",
    )
    kind = serializers.ChoiceField(
        choices=sorted(SETTABLE_KINDS),
        required=False,
        help_text="set_kind only, and required there: the row's flow kind. Transfer is "
        "set by pairing, not here.",
    )


class BudgetsEdit(serializers.Serializer[Any]):
    """The body of PUT /budgets: category id to a limit in minor units, or null to remove it."""

    limits = serializers.DictField(
        child=serializers.IntegerField(allow_null=True, min_value=0, max_value=_INT64 - 1)
    )

    def validate_limits(self, value: dict[str, int | None]) -> dict[int, int | None]:
        parsed: dict[int, int | None] = {}
        for key, limit in value.items():
            if not key.isascii() or not key.isdigit() or not 0 < int(key) < _INT64:
                raise serializers.ValidationError(f"{key!r} is not a category id.")
            parsed[int(key)] = limit
        return parsed


class SubscriptionEdit(serializers.Serializer[Any]):
    status = serializers.ChoiceField(choices=["dismissed", "active"])


class ValuationCreate(serializers.Serializer[Any]):
    account = serializers.IntegerField(min_value=1, max_value=_INT64 - 1)
    as_of = serializers.DateField()
    amount = serializers.IntegerField(min_value=-_INT64, max_value=_INT64 - 1)


class ValuationSerializer(serializers.Serializer[Any]):
    id = serializers.IntegerField()
    account = serializers.IntegerField(source="account_id")
    as_of = serializers.DateField()
    amount = MoneyField("amount", "currency")
