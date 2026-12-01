from datetime import datetime

from django import forms
from django.conf import settings

from connections.domain.statements import StatementError
from connections.models import Connection, ConnectorType, Institution
from ledger.services.imports import ImportResult, import_statement


class _ConnectionChoice(forms.ModelChoiceField[Connection]):
    def label_from_instance(self, obj: Connection) -> str:
        return f"{obj.institution.name} (connection {obj.pk})"


class ImportForm(forms.Form):
    """Upload a statement file, into an existing file connection or a new institution."""

    file = forms.FileField(label="Statement file")
    connection = _ConnectionChoice(
        queryset=Connection.objects.none(), required=False, label="Existing connection"
    )
    new_institution = forms.CharField(
        max_length=Institution._meta.get_field("name").max_length,
        required=False,
        label="Or a new institution",
    )

    def __init__(self, *args: object, **kwargs: object) -> None:
        super().__init__(*args, **kwargs)  # type: ignore[arg-type]
        field = self.fields["connection"]
        assert isinstance(field, forms.ModelChoiceField)
        field.queryset = Connection.objects.filter(
            institution__connector_type=ConnectorType.FILE
        ).select_related("institution")

    def clean(self) -> dict[str, object]:
        cleaned: dict[str, object] = super().clean() or {}
        if cleaned.get("connection") and str(cleaned.get("new_institution", "")).strip():
            raise forms.ValidationError("Choose an existing connection or a new name, not both.")
        return cleaned

    def run(self, *, now: datetime | None = None) -> ImportResult:
        """Import the uploaded file as of `now` (default: the current time).

        Raises `StatementError` when it is refused.
        """
        upload = self.cleaned_data["file"]
        if upload.size > settings.IMPORT_MAX_BYTES:
            raise StatementError("too_large")
        connection = self.cleaned_data["connection"]
        return import_statement(
            filename=upload.name,
            data=upload.read(),
            connection_id=connection.pk if connection else None,
            new_institution=self.cleaned_data["new_institution"].strip(),
            now=now,
        )


_SHOWN_FIXED = (
    "rows",
    "new",
    "duplicates",
    "too_old",
    "pending_skipped",
    "balances",
    "accounts_created",
)


def other_counts(result: ImportResult) -> list[tuple[str, int]]:
    """Every non-zero count the page doesn't show as a fixed line, so no skipped row goes unseen."""
    shown = []
    for key, value in sorted(result.counts.items()):
        if key in _SHOWN_FIXED or not value:
            continue
        label = f"rejected: {key[9:]}" if key.startswith("rejected_") else key.replace("_", " ")
        shown.append((label, value))
    return shown
