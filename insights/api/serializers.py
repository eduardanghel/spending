"""Wire shapes for the summary and widget. Money is always `{amount, currency}`."""

from typing import Any

from rest_framework import serializers

from insights.selectors import SummaryReport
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
