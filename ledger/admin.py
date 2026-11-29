from datetime import date, timedelta

from django import forms
from django.contrib import admin
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import Q, QuerySet
from django.forms import ModelForm
from django.http import HttpRequest, HttpResponse
from django.template.response import TemplateResponse
from django.urls import URLPattern, path
from django.utils import timezone

from connections.domain.statements import StatementError
from connections.models import RawRecord
from ledger.forms import ImportForm, import_error_message, other_counts
from ledger.models import (
    Category,
    FxRate,
    RefundLink,
    Residence,
    Rule,
    Transaction,
    TransferPair,
    Trip,
)
from ledger.selectors import reconcile


class ReconciliationForm(forms.Form):
    """The date range, as `?from=&to=`. `from` is a keyword, so the fields are added here."""

    def __init__(self, *args: object, **kwargs: object) -> None:
        super().__init__(*args, **kwargs)  # type: ignore[arg-type]
        self.fields["from"] = forms.DateField(label="From")
        self.fields["to"] = forms.DateField(label="To")

    def clean(self) -> dict[str, object]:
        cleaned: dict[str, object] = super().clean() or {}
        start, end = cleaned.get("from"), cleaned.get("to")
        if isinstance(start, date) and isinstance(end, date) and start > end:
            raise forms.ValidationError("The start date must not be after the end date.")
        return cleaned


def previous_month() -> tuple[date, date]:
    first_of_this = timezone.localdate().replace(day=1)
    last_of_previous = first_of_this - timedelta(days=1)
    return last_of_previous.replace(day=1), last_of_previous


@admin.register(Category)
class CategoryAdmin(admin.ModelAdmin[Category]):
    list_display = ("name", "parent", "is_spend")
    list_filter = ("is_spend", "parent")
    search_fields = ("name",)
    actions = ("mark_branch_spend", "mark_branch_not_spend")

    @admin.action(description="Mark the whole branch as spend", permissions=["change"])
    def mark_branch_spend(self, request: HttpRequest, queryset: QuerySet[Category]) -> None:
        self._set_branch(request, queryset, is_spend=True)

    @admin.action(description="Mark the whole branch as not spend", permissions=["change"])
    def mark_branch_not_spend(self, request: HttpRequest, queryset: QuerySet[Category]) -> None:
        self._set_branch(request, queryset, is_spend=False)

    def _set_branch(
        self, request: HttpRequest, queryset: QuerySet[Category], *, is_spend: bool
    ) -> None:
        """A selected child stands for its parent, because a branch flips as one."""
        top_ids = {parent or pk for pk, parent in queryset.values_list("id", "parent_id")}
        with transaction.atomic():
            branch = Category.objects.select_for_update().filter(
                Q(id__in=top_ids) | Q(parent_id__in=top_ids)
            )
            locked = list(branch.order_by("id"))
            for top in (c for c in locked if c.id in top_ids):
                top.set_branch_is_spend(is_spend)
        count = len(top_ids)
        word = "spend" if is_spend else "not spend"
        self.message_user(request, f"Marked {count} branch{'es' if count != 1 else ''} as {word}.")


@admin.register(Trip)
class TripAdmin(admin.ModelAdmin[Trip]):
    list_display = ("name", "start", "end", "countries", "source", "name_edited")
    list_filter = ("source", "name_edited")
    date_hierarchy = "start"
    search_fields = ("name",)
    readonly_fields = ("auto_name", "name_edited")

    def save_model(
        self, request: HttpRequest, obj: Trip, form: ModelForm[Trip], change: bool
    ) -> None:
        if change and "name" in form.changed_data:
            obj.name_edited = True  # the trips stage keeps a name Eddie chose
        super().save_model(request, obj, form, change)


@admin.register(Residence)
class ResidenceAdmin(admin.ModelAdmin[Residence]):
    list_display = ("country", "since")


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
        "trip_locked",
        "status",
        "flow_kind",
        "currency",
        "account",
        "category",
    )
    search_fields = ("merchant", "description", "external_id")
    date_hierarchy = "booked_on"
    list_select_related = ("account", "category")
    raw_id_fields = ("account", "category", "trip", "category_rule", "category_suggestion")
    readonly_fields = (
        "category_source",
        "category_rule",
        "category_suggestion",
        "category_confidence",
        "category_review",
        "category_attempts",
        "created_at",
        "updated_at",
    )
    change_list_template = "admin/ledger/transaction/change_list.html"

    def save_model(
        self, request: HttpRequest, obj: Transaction, form: ModelForm[Transaction], change: bool
    ) -> None:
        # A trip or kind Eddie sets by hand (clearing the trip included) is locked, as in the
        # API, so the next sync keeps it. Unticking the lock in the same save still wins.
        changed = form.changed_data
        if "trip" in changed and "trip_locked" not in changed:
            obj.trip_locked = True
        if "flow_kind" in changed and "flow_kind_locked" not in changed:
            obj.flow_kind_locked = True
        super().save_model(request, obj, form, change)

    def get_urls(self) -> list[URLPattern]:
        custom = path(
            "reconciliation/",
            self.admin_site.admin_view(self.reconciliation_view),
            name="ledger_transaction_reconciliation",
        )
        upload = path(
            "import/",
            self.admin_site.admin_view(self.import_view),
            name="ledger_transaction_import",
        )
        return [custom, upload, *super().get_urls()]

    def import_view(self, request: HttpRequest) -> HttpResponse:
        if not self.has_add_permission(request):
            raise PermissionDenied
        result = error = None
        if request.method == "POST":
            form = ImportForm(request.POST, request.FILES)
            if form.is_valid():
                try:
                    result = form.run()
                except StatementError as exc:
                    error = import_error_message(exc)
                else:
                    form = ImportForm()
        else:
            form = ImportForm()
        context = {
            **self.admin_site.each_context(request),
            "title": "Import a statement",
            "opts": self.model._meta,
            "form": form,
            "result": result,
            "other_counts": other_counts(result) if result else [],
            "earlier": (
                RawRecord.objects.filter(id=result.record_id).first()
                if result and result.already_imported
                else None
            ),
            "error": error,
        }
        return TemplateResponse(request, "admin/ledger/import.html", context)

    def reconciliation_view(self, request: HttpRequest) -> HttpResponse:
        if "from" in request.GET or "to" in request.GET:
            form = ReconciliationForm(request.GET)
        else:
            start, end = previous_month()
            form = ReconciliationForm({"from": start.isoformat(), "to": end.isoformat()})
        report = None
        if form.is_valid():
            report = reconcile(form.cleaned_data["from"], form.cleaned_data["to"])
        context = {
            **self.admin_site.each_context(request),
            "title": "Reconciliation",
            "opts": self.model._meta,
            "form": form,
            "report": report,
        }
        return TemplateResponse(request, "admin/ledger/reconciliation.html", context)


@admin.register(TransferPair)
class TransferPairAdmin(admin.ModelAdmin[TransferPair]):
    list_display = ("id", "out_txn", "in_txn", "confidence", "method", "created_at")
    list_filter = ("method",)
    raw_id_fields = ("out_txn", "in_txn")


@admin.register(RefundLink)
class RefundLinkAdmin(admin.ModelAdmin[RefundLink]):
    list_display = ("id", "refund_txn", "original_txn", "method", "created_at")
    raw_id_fields = ("refund_txn", "original_txn")


@admin.register(Rule)
class RuleAdmin(admin.ModelAdmin[Rule]):
    list_display = (
        "id",
        "priority",
        "match_merchant_regex",
        "match_merchant_exact",
        "match_account",
        "set_category",
        "set_flow_kind",
        "source",
        "is_active",
    )
    list_filter = ("source", "is_active", "set_flow_kind", "set_category")
    search_fields = ("match_merchant_regex", "match_merchant_exact")
    readonly_fields = ("confirmations",)
