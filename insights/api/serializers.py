"""Wire shapes for the summary and widget. Money is always `{amount, currency}`."""

from typing import Any

from rest_framework import serializers

from insights.selectors import BudgetReport, SummaryReport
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
    suggestion_id = serializers.IntegerField(allow_null=True)
    confidence = serializers.DecimalField(
        max_digits=4, decimal_places=3, allow_null=True, coerce_to_string=True
    )


class ReviewPageSerializer(serializers.Serializer[Any]):
    count = serializers.IntegerField()
    next = serializers.URLField(allow_null=True)
    results = ReviewItemSerializer(many=True)
