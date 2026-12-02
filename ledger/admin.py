from datetime import date, timedelta
from typing import Any, cast

from django import forms
from django.contrib import admin, messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError
from django.db.models import Model, QuerySet
from django.forms import ModelForm
from django.http import HttpRequest, HttpResponse, HttpResponseRedirect
from django.template.response import TemplateResponse
from django.urls import URLPattern, path, reverse
from django.utils import timezone

from connections.domain.statements import StatementError
from connections.models import RawRecord
from ledger.forms import ImportForm, other_counts
from ledger.models import (
    Category,
    FlowKind,
    FxRate,
    RefundLink,
    Residence,
    Rule,
    Transaction,
    TransferPair,
    Trip,
)
from ledger.selectors import reconcile
from ledger.services import legs, review
from ledger.services.categories import set_branch_is_spend
from ledger.services.flow import reclassify
from ledger.services.imports import import_error_message
from ledger.services.refunds import hold_for_link
from ledger.services.trips import TripEditRefused, TripGone, edit_trip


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
        ids = list(queryset.values_list("id", flat=True))
        try:
            count = set_branch_is_spend(ids, is_spend=is_spend)
        except ValidationError as error:
            self.message_user(request, " ".join(error.messages), level=messages.ERROR)
            return
        word = "spend" if is_spend else "not spend"
        self.message_user(request, f"Marked {count} branch{'es' if count != 1 else ''} as {word}.")


class ShownValuesForm[M: Model](ModelForm[M]):
    """Posts back the values it showed, so `changed_data` is what Eddie changed.

    Without that, every field a sync moved after the form opened looks changed, because the
    view compares the post with the row as it is now.
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        for name, field in self.fields.items():
            # A post without the shown values is compared with the row as loaded, as usual.
            field.show_hidden_initial = not self.is_bound or self.add_initial_prefix(name) in (
                self.data
            )

    def shown(self, name: str) -> Any:
        """The value the form showed for a field when it opened, as `changed_data` uses it.

        A post without the shown values (not a browser's) gets the row as it is now, so a
        check against it passes, just as `changed_data` then sees only the posted changes.
        """
        bound = self[name]
        if not (self.is_bound and bound.field.show_hidden_initial):
            return bound.initial
        widget = bound.field.hidden_widget()
        posted = widget.value_from_datadict(self.data, self.files, bound.html_initial_name)
        return bound.field.to_python(posted)


class TripAdminForm(ShownValuesForm[Trip]):
    pass


@admin.register(Trip)
class TripAdmin(admin.ModelAdmin[Trip]):
    form = TripAdminForm
    list_display = ("name", "start", "end", "countries", "source", "name_edited")
    list_filter = ("source", "name_edited")
    date_hierarchy = "start"
    search_fields = ("name",)
    readonly_fields = ("auto_name", "name_edited")

    def save_model(
        self, request: HttpRequest, obj: Trip, form: ModelForm[Trip], change: bool
    ) -> None:
        if not change:
            super().save_model(request, obj, form, change)
            return
        saved = edit_trip(obj.pk, {name: getattr(obj, name) for name in form.changed_data})
        obj.name_edited = saved.name_edited

    def changeform_view(
        self,
        request: HttpRequest,
        object_id: str | None = None,
        form_url: str = "",
        extra_context: dict[str, Any] | None = None,
    ) -> HttpResponse:
        try:
            return super().changeform_view(request, object_id, form_url, extra_context)
        except TripGone:
            self.message_user(
                request,
                "This trip no longer exists. A sync removed it after you opened it, so "
                "nothing was saved.",
                messages.ERROR,
            )
            return HttpResponseRedirect(reverse("admin:ledger_trip_changelist"))
        except TripEditRefused as exc:
            # Eddie's change, laid over what a sync wrote meanwhile, doesn't hold together.
            self.message_user(
                request,
                f"A sync changed this trip while you edited it, and your change no longer "
                f"fits: {' '.join(exc.messages)} Nothing was saved.",
                messages.ERROR,
            )
            return HttpResponseRedirect(request.path)


@admin.register(Residence)
class ResidenceAdmin(admin.ModelAdmin[Residence]):
    list_display = ("country", "since")


@admin.register(FxRate)
class FxRateAdmin(admin.ModelAdmin[FxRate]):
    list_display = ("date", "currency", "quote_currency", "rate")
    list_filter = ("currency",)
    date_hierarchy = "date"


class SyncClash(Exception):
    """Eddie's edit, laid over what a sync wrote while the form was open, broke a check."""


class TransactionAdminForm(ShownValuesForm[Transaction]):
    def clean_flow_kind(self) -> str:
        kind: str = self.cleaned_data["flow_kind"]
        if "flow_kind" in self.changed_data and kind == FlowKind.TRANSFER:
            # As in the API: only a pair is a transfer, so one leg can't be marked alone.
            raise ValidationError(
                "A transfer is made by pairing two rows. Pair them from the review inbox.",
                code="invalid",
            )
        return kind

    def clean(self) -> dict[str, Any]:
        cleaned: dict[str, Any] = super().clean() or {}
        kind, locked = cleaned.get("flow_kind"), cleaned.get("flow_kind_locked")
        if "flow_kind" in self.changed_data and kind == "" and locked:
            # A row locked with no kind would stay unclassified. Unlocked, the next sync
            # classifies it, which is how a row is handed back.
            self.add_error(
                "flow_kind",
                ValidationError(
                    "Choose a flow kind. To let the next sync classify the row, untick its lock.",
                    code="invalid",
                ),
            )
        return cleaned


@admin.register(Transaction)
class TransactionAdmin(admin.ModelAdmin[Transaction]):
    form = TransactionAdminForm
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
        if not change:
            super().save_model(request, obj, form, change)
            return
        # Only what Eddie changed is written, onto the row as it is now. A trip or kind
        # (clearing the trip included) goes through the review services, as in the API.
        fields = [Transaction._meta.get_field(name) for name in form.changed_data]
        changes = {f.attname: getattr(obj, f.attname) for f in fields if f.concrete}
        # A blank kind hands the row back unlocked, but only if no lock was set meanwhile:
        # the service compares the lock the form showed with the row's under its lock.
        lock_shown = bool(cast(TransactionAdminForm, form).shown("flow_kind_locked"))
        try:
            review.edit_transaction(obj.pk, changes, lock_shown=lock_shown)
        except IntegrityError as exc:
            raise SyncClash from exc
        obj.refresh_from_db()  # the admin's log and message describe the row as saved

    def changeform_view(
        self,
        request: HttpRequest,
        object_id: str | None = None,
        form_url: str = "",
        extra_context: dict[str, Any] | None = None,
    ) -> HttpResponse:
        # These errors end the view's transaction, so nothing of the save is kept.
        try:
            return super().changeform_view(request, object_id, form_url, extra_context)
        except SyncClash:
            # Eddie's change, laid over what a sync wrote while the form was open, breaks a
            # rule the database checks, such as an original amount's sign.
            self.message_user(
                request,
                "This row changed in a sync while you were editing. Reload it and try "
                "again. Nothing was saved.",
                messages.ERROR,
            )
            return HttpResponseRedirect(request.path)
        except review.KindLockedSince:
            self.message_user(
                request,
                "This row's flow kind was locked after you opened it, so clearing the kind "
                "would undo that. Reload it and try again. Nothing was saved.",
                messages.ERROR,
            )
            return HttpResponseRedirect(request.path)
        except review.TripMissing:
            self.message_user(
                request,
                "The trip you chose no longer exists. A sync removed it after you opened "
                "this page. Nothing was saved.",
                messages.ERROR,
            )
            return HttpResponseRedirect(request.path)
        except review.ReviewStale:
            self.message_user(
                request,
                "This transaction no longer exists. It was removed after you opened it. "
                "Nothing was saved.",
                messages.ERROR,
            )
            return HttpResponseRedirect(reverse("admin:ledger_transaction_changelist"))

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


class TransferPairAdminForm(ShownValuesForm[TransferPair]):
    # The legs an edit takes out of the pair, which are no transfer once it saves.
    released: list[int]
    # The rows the form locked, which the save may lock again without waiting.
    held: set[int]

    def shown_leg(self, name: str) -> int | None:
        """The id of the leg the form showed, even if that row has since been deleted."""
        bound = self[name]
        if not (self.is_bound and bound.field.show_hidden_initial):
            value = bound.initial
        else:
            widget = bound.field.hidden_widget()
            value = widget.value_from_datadict(self.data, self.files, bound.html_initial_name)
        try:
            return int(getattr(value, "pk", value))
        except (TypeError, ValueError):
            return None

    def clean(self) -> dict[str, Any]:
        cleaned: dict[str, Any] = super().clean() or {}
        self.released = []
        self.held = set()
        out, into = cleaned.get("out_txn"), cleaned.get("in_txn")
        if out is None or into is None:
            return cleaned
        # As `pair_with` does: the legs, their refunds and the purchases they refund stay
        # locked until the pair commits, so the refunds stage and a hand link both wait.
        # The legs an edit lets go are locked with them, since their kinds change too.
        # They are the legs Eddie saw: the pair as it is now may have moved since.
        ids = [out.id, into.id]
        shown = (self.shown_leg("out_txn"), self.shown_leg("in_txn"))
        if self.instance.pk is not None:
            self.released = [i for i in shown if i is not None and i not in ids]
        held = legs.hold_legs(ids, also=self.released)
        self.held = set(held)
        if self.instance.pk is not None:
            # Locked after its legs, as every writer of a pair locks it. Another edit or a
            # delete committed since the form opened would be undone by this save.
            now = (
                TransferPair.objects.select_for_update()
                .filter(pk=self.instance.pk)
                .values_list("out_txn_id", "in_txn_id")
                .first()
            )
            if now != shown:
                self.add_error(
                    None,
                    ValidationError(
                        "This pair changed while you were editing. Reload and try again.",
                        code="stale",
                    ),
                )
                return cleaned
        gone = [field for field, row in (("out_txn", out), ("in_txn", into)) if row.id not in held]
        for field in gone:
            self.add_error(
                field, ValidationError("This transaction no longer exists.", code="invalid")
            )
        if gone:
            return cleaned
        # As `pair_with` and the transfers stage: a pending row may yet change or vanish.
        unbooked = [
            field
            for field, row in (("out_txn", out), ("in_txn", into))
            if held[row.id].status != Transaction.Status.BOOKED
        ]
        for field in unbooked:
            self.add_error(
                field,
                ValidationError("Only booked transactions can be paired.", code="invalid"),
            )
        if unbooked:
            return cleaned
        try:
            legs.refuse_hand_links(ids)
        except ValidationError as exc:
            self.add_error(None, exc)
            return cleaned
        if legs.links_moved(ids, held):
            self.add_error(
                None,
                ValidationError(
                    "A refund link on one of these transactions changed while you were "
                    "saving. Try again.",
                    code="invalid",
                ),
            )
        return cleaned


@admin.register(TransferPair)
class TransferPairAdmin(admin.ModelAdmin[TransferPair]):
    form = TransferPairAdminForm
    list_display = ("id", "out_txn", "in_txn", "confidence", "method", "created_at")
    list_filter = ("method",)
    raw_id_fields = ("out_txn", "in_txn")

    def save_model(
        self,
        request: HttpRequest,
        obj: TransferPair,
        form: ModelForm[TransferPair],
        change: bool,
    ) -> None:
        super().save_model(request, obj, form, change)
        # Under the form's locks, as `pair_with` does: pairing is Eddie's newest word, so
        # it clears a "not a transfer" lock and the transfer item on the legs. An edit that
        # keeps the legs, such as a new confidence, says nothing new about them, so a lock
        # or item set since stays. A leg is no purchase and no refund now, so its auto
        # links go, and every row whose kind this changes, a leg the edit let go
        # included, takes its new kind at once.
        ids = [obj.out_txn_id, obj.in_txn_id]
        if not change or {"out_txn", "in_txn"} & set(form.changed_data):
            Transaction.objects.filter(id__in=ids).update(
                review_reason="",
                needs_review=False,
                flow_kind_locked=False,
                updated_at=timezone.now(),
            )
        pair_form = cast(TransferPairAdminForm, form)
        unlinked, freed = legs.clear_legs(ids, pair_form.held)
        released = pair_form.released
        reclassify([*ids, *released, *unlinked, *freed])

    def delete_model(self, request: HttpRequest, obj: TransferPair) -> None:
        legs.release_pairs(TransferPair.objects.filter(id=obj.id))

    def delete_queryset(self, request: HttpRequest, queryset: QuerySet[TransferPair]) -> None:
        legs.release_pairs(queryset)


class RefundLinkAdminForm(forms.ModelForm[RefundLink]):
    def clean(self) -> dict[str, Any]:
        cleaned: dict[str, Any] = super().clean() or {}
        refund, original = cleaned.get("refund_txn"), cleaned.get("original_txn")
        if refund is None or original is None:
            return cleaned
        # The rows stay locked until the admin's transaction commits the link, so a
        # pairing can't commit in between: it waits, and then refuses the hand link.
        paired = hold_for_link(refund.id, original.id, link_id=self.instance.pk)
        for field, row in (("refund_txn", refund), ("original_txn", original)):
            if row.id in paired:
                self.add_error(
                    field,
                    ValidationError(
                        "This transaction is paired as a transfer, so it can't be part of a "
                        "refund. Unpair it first.",
                        code="invalid",
                    ),
                )
        return cleaned


@admin.register(RefundLink)
class RefundLinkAdmin(admin.ModelAdmin[RefundLink]):
    form = RefundLinkAdminForm
    list_display = ("id", "refund_txn", "original_txn", "method", "created_at")
    raw_id_fields = ("refund_txn", "original_txn")
    # Only the refunds stage makes `auto` links, and its fixes rely on that.
    readonly_fields = ("method",)

    def save_model(
        self,
        request: HttpRequest,
        obj: RefundLink,
        form: ModelForm[RefundLink],
        change: bool,
    ) -> None:
        # A link Eddie makes, or moves to other rows, is his. Left `auto`, the next run
        # would decide it again. Saving an auto link untouched leaves it to the stage.
        if not change or {"refund_txn", "original_txn"} & set(form.changed_data):
            obj.method = TransferPair.Method.MANUAL
        super().save_model(request, obj, form, change)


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
