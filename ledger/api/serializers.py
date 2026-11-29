"""Wire shapes for the transaction list. Description is deliberately absent: it can hold
names and references, so it is searchable but never sent."""

from typing import Any

from rest_framework import serializers

from ledger.models import Transaction
from spending.api import MoneyField


class Ref(serializers.Serializer[Any]):
    id = serializers.IntegerField()
    name = serializers.CharField()


class TransactionFilter(serializers.Serializer[Any]):
    """Query params. Paging params are read by the paginator."""

    category = serializers.IntegerField(min_value=1, max_value=2**63 - 1, required=False)
    account = serializers.IntegerField(min_value=1, max_value=2**63 - 1, required=False)
    trip = serializers.IntegerField(min_value=1, max_value=2**63 - 1, required=False)
    q = serializers.CharField(max_length=100, required=False, allow_blank=True)


class TransactionSerializer(serializers.ModelSerializer[Transaction]):
    amount = MoneyField("amount", "currency")
    amount_reporting = MoneyField("amount_reporting", "reporting_currency")
    original = MoneyField("original_amount", "original_currency")
    fx_rate = serializers.DecimalField(
        max_digits=20, decimal_places=10, coerce_to_string=True, allow_null=True
    )
    category = Ref(allow_null=True)
    trip = Ref(allow_null=True)
    account = Ref()
    needs_review = serializers.SerializerMethodField()

    class Meta:
        model = Transaction
        fields = [
            "id",
            "booked_on",
            "merchant",
            "amount",
            "amount_reporting",
            "original",
            "fx_rate",
            "fx_source",
            "flow_kind",
            "category",
            "category_source",
            "trip",
            "account",
            "status",
            "needs_review",
        ]
        read_only_fields = fields

    def get_needs_review(self, obj: Transaction) -> bool:
        return obj.needs_review or obj.category_review


class TripSerializer(serializers.Serializer[Any]):
    id = serializers.IntegerField()
    name = serializers.CharField()
    start = serializers.DateField()
    end = serializers.DateField(allow_null=True)
    countries = serializers.ListField(child=serializers.CharField())
    spend = MoneyField("spend", "currency")
    unconverted = serializers.IntegerField()
