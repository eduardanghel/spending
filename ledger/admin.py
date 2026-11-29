from django.contrib import admin

from ledger.models import Category, FxRate, RefundLink, Rule, Transaction, TransferPair, Trip


@admin.register(Category)
class CategoryAdmin(admin.ModelAdmin[Category]):
    list_display = ("name", "parent", "is_spend")
    list_filter = ("is_spend", "parent")
    search_fields = ("name",)


@admin.register(Trip)
class TripAdmin(admin.ModelAdmin[Trip]):
    list_display = ("name", "start", "end", "countries")
    date_hierarchy = "start"
    search_fields = ("name",)


@admin.register(FxRate)
class FxRateAdmin(admin.ModelAdmin[FxRate]):
    list_display = ("date", "currency", "quote_currency", "rate")
    list_filter = ("currency",)
    date_hierarchy = "date"


@admin.register(Transaction)
class TransactionAdmin(admin.ModelAdmin[Transaction]):
    list_display = (
        "booked_on",
        "account",
        "merchant",
        "amount",
        "currency",
        "amount_reporting",
        "reporting_currency",
        "flow_kind",
        "category",
        "status",
        "needs_review",
        "review_reason",
    )
    list_filter = (
        "needs_review",
        "review_reason",
        "flow_kind_locked",
        "status",
        "flow_kind",
        "currency",
        "account",
        "category",
    )
    search_fields = ("merchant", "description", "external_id")
    date_hierarchy = "booked_on"
    raw_id_fields = ("account", "category", "trip")
    list_select_related = ("account", "category")
    readonly_fields = ("created_at", "updated_at")


@admin.register(TransferPair)
class TransferPairAdmin(admin.ModelAdmin[TransferPair]):
    list_display = ("id", "out_txn", "in_txn", "confidence", "method", "created_at")
    list_filter = ("method",)
    raw_id_fields = ("out_txn", "in_txn")


@admin.register(RefundLink)
class RefundLinkAdmin(admin.ModelAdmin[RefundLink]):
    list_display = ("id", "refund_txn", "original_txn", "created_at")
    raw_id_fields = ("refund_txn", "original_txn")


@admin.register(Rule)
class RuleAdmin(admin.ModelAdmin[Rule]):
    list_display = (
        "id",
        "priority",
        "match_merchant_regex",
        "match_account",
        "set_category",
        "set_flow_kind",
        "source",
        "is_active",
    )
    list_filter = ("source", "is_active", "set_flow_kind", "set_category")
    search_fields = ("match_merchant_regex",)
