from django.contrib import admin
from django.db import transaction
from django.db.models import QuerySet
from django.forms import ModelForm
from django.http import HttpRequest

from insights.models import Budget, DebtTerms, ManualValuation, Subscription
from insights.services.valuations import snapshot_valuations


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
    """Each change runs with its snapshot refresh in one transaction, so a failed refresh
    leaves the valuations and their snapshots as they were."""

    list_display = ("account", "as_of", "amount", "currency")
    list_filter = ("account",)
    date_hierarchy = "as_of"

    def save_model(
        self,
        request: HttpRequest,
        obj: ManualValuation,
        form: ModelForm[ManualValuation],
        change: bool,
    ) -> None:
        with transaction.atomic():
            old_account_id = None
            if change and obj.pk:
                old = ManualValuation.objects.filter(pk=obj.pk)
                old_account_id = old.values_list("account_id", flat=True).first()
            super().save_model(request, obj, form, change)
            ids = {obj.account_id}
            if old_account_id is not None:
                ids.add(old_account_id)
            snapshot_valuations(ids)

    def delete_model(self, request: HttpRequest, obj: ManualValuation) -> None:
        account_id = obj.account_id
        with transaction.atomic():
            super().delete_model(request, obj)
            snapshot_valuations([account_id])

    def delete_queryset(self, request: HttpRequest, queryset: QuerySet[ManualValuation]) -> None:
        with transaction.atomic():
            account_ids = set(queryset.values_list("account_id", flat=True))
            super().delete_queryset(request, queryset)
            snapshot_valuations(account_ids)


@admin.register(DebtTerms)
class DebtTermsAdmin(admin.ModelAdmin[DebtTerms]):
    list_display = ("account", "apr", "promo_apr", "promo_ends_on", "min_payment", "currency")
    list_filter = ("promo_ends_on",)
