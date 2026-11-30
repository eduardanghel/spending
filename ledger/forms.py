from datetime import datetime

from django import forms
from django.conf import settings

from connections.domain.statements import StatementError
from connections.models import Connection, ConnectorType, Institution
from ledger.services.imports import ImportResult, import_statement

# One plain sentence per refusal code. `StatementError` carries only the code.
IMPORT_ERRORS = {
    "unknown_format": "This file isn't a statement format we can read.",
    "ambiguous_format": "This file matches more than one statement format, so we can't pick one.",
    "too_large": "This file is too large to import.",
    "bad_file": "This file couldn't be read as a statement.",
    "balance_mismatch": "The balances in this file don't add up, so nothing was imported.",
    "no_accounts": "This file has no accounts in it.",
    "no_valid_rows": (
        "Every row in this file was rejected or is still pending, so nothing was imported."
    ),
    "only_pending": (
        "Every row in this file is still pending, so nothing was imported. "
        "Import it again once they have posted."
    ),
    "unknown_account": "This file names an account we don't know, and there is nowhere to put it.",
    "account_conflict": "This file can't go into that connection.",
}
# One sentence per reason an `account_conflict` gives for where the file can't go.
ACCOUNT_CONFLICTS = {
    "other_connection": (
        "An account in this file already belongs to another connection, so the file can't go here."
    ),
    "two_homes": "Choose an existing connection or a new name, not both.",
    "no_connection": "The chosen connection doesn't exist.",
    "not_file": "That connection isn't a file import, so it can't take statement files.",
    "revoked": (
        "This connection is revoked, so nothing can be imported into it. Set its status "
        "back to active in the admin to import into it again."
    ),
    "name_taken": "An institution with that name already exists. Choose its connection instead.",
    "name_too_long": "The new institution name is too long.",
}
GENERIC_IMPORT_ERROR = "This file couldn't be imported."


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


def import_error_message(error: StatementError) -> str:
    if error.code == "account_conflict" and error.reason in ACCOUNT_CONFLICTS:
        return ACCOUNT_CONFLICTS[error.reason]
    return IMPORT_ERRORS.get(error.code, GENERIC_IMPORT_ERROR)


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
