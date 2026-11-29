from django.contrib import admin

from insights.models import Budget, DebtTerms, ManualValuation, Subscription


@admin.register(Budget)
class BudgetAdmin(admin.ModelAdmin[Budget]):
    list_display = ("month", "category", "limit", "currency")
    list_filter = ("month", "category")


@admin.register(Subscription)
class SubscriptionAdmin(admin.ModelAdmin[Subscription]):
    list_display = (
        "merchant",
        "interval_days",
        "typical_amount",
        "currency",
        "last_seen",
        "status",
    )
    list_filter = ("status", "interval_days", "currency")
    search_fields = ("merchant",)


@admin.register(ManualValuation)
class ManualValuationAdmin(admin.ModelAdmin[ManualValuation]):
    list_display = ("account", "as_of", "amount", "currency")
    list_filter = ("account",)
    date_hierarchy = "as_of"


@admin.register(DebtTerms)
class DebtTermsAdmin(admin.ModelAdmin[DebtTerms]):
    list_display = ("account", "apr", "promo_apr", "promo_ends_on", "min_payment", "currency")
    list_filter = ("promo_ends_on",)
