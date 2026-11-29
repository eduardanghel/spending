from dataclasses import dataclass

from django.contrib import admin, messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import QuerySet
from django.forms import ModelForm
from django.http import HttpRequest, HttpResponse, HttpResponseRedirect
from django.template.response import TemplateResponse
from django.urls import URLPattern, path, reverse

from insights.forms import KIND_CHOICES, ReviewActionForm
from insights.models import Budget, DebtTerms, ManualValuation, Subscription
from insights.selectors import ReviewItem, cursor, review_count, review_items
from insights.services.review import resolve
from insights.services.valuations import snapshot_valuations
from ledger.models import Category
from ledger.services.review import ReviewStale

PAGE_SIZE = 50
STALE_MESSAGE = "That item was already resolved or no longer exists."
REVIEW_PERMS = ("insights.change_subscription", "ledger.change_transaction")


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


# --- review inbox (spec S4.4) ---------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ReviewLine:
    item: ReviewItem
    suggestion: str | None


def _error_messages(exc: ValidationError) -> list[str]:
    return [str(m) for m in exc.messages]


def _post(request: HttpRequest) -> HttpResponseRedirect:
    """Resolve one item and go back to the inbox. Messages never carry merchant text."""
    form = ReviewActionForm(request.POST)
    if not form.is_valid():
        for field, errors in form.errors.items():
            label = "" if field == "__all__" else f"{field}: "
            for error in errors:
                messages.error(request, f"{label}{error}")
    else:
        try:
            resolve(form.cleaned_data["item_id"], form.cleaned_data["action"], **form.params())
        except ReviewStale:
            messages.warning(request, STALE_MESSAGE)
        except ValidationError as exc:
            for message in _error_messages(exc):
                messages.error(request, message)
        else:
            messages.success(request, "Resolved.")
    return HttpResponseRedirect(reverse("insights_review"), status=303)


def review_view(request: HttpRequest) -> HttpResponse:
    """Everything waiting on Eddie, with the actions that fit each item."""
    if not (request.user.is_superuser or request.user.has_perms(REVIEW_PERMS)):
        raise PermissionDenied
    if request.method == "POST":
        return _post(request)
    before = request.GET.get("before") or None
    try:
        items = review_items(limit=PAGE_SIZE + 1, before=before)
    except ValueError:
        before = None
        items = review_items(limit=PAGE_SIZE + 1)
    more = len(items) > PAGE_SIZE
    items = items[:PAGE_SIZE]
    categories = list(Category.objects.select_related("parent"))
    names = {c.pk: str(c) for c in categories}
    context = {
        **admin.site.each_context(request),
        "title": "Review inbox",
        "lines": [
            ReviewLine(i, names.get(i.suggestion_id) if i.suggestion_id else None) for i in items
        ],
        "total": review_count(),
        "categories": categories,
        "kinds": KIND_CHOICES,
        "next_cursor": cursor(items[-1]) if more else None,
        "paged": before is not None,
    }
    return TemplateResponse(request, "admin/insights/review.html", context)


def review_urls() -> list[URLPattern]:
    """Mounted at /admin/insights/ by spending.urls, ahead of the admin site's own urls,
    because a ModelAdmin can only add urls under its own model's path."""
    return [path("review/", admin.site.admin_view(review_view), name="insights_review")]
