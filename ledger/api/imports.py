"""`POST /api/v1/imports`: a statement file from the share extension, imported as the admin
upload does (M5 spec S4.2). The only route that takes a multipart body.

Nothing here logs. The importer logs the format, size and counts, never the filename, which
can name the bank and the account.
"""

from typing import Any

from django.conf import settings
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiResponse, extend_schema, extend_schema_field
from rest_framework import serializers, status
from rest_framework.parsers import MultiPartParser
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from ledger.services.imports import StatementError, import_error_message, import_statement

# Room for the multipart boundaries and the two small fields around the file, so a file
# just under the cap isn't refused from the header. A file between the cap and this is
# refused by the view's own `upload.size` check, once the form is parsed.
_FORM_OVERHEAD = 64 * 1024


@extend_schema_field(OpenApiTypes.BINARY)
class _UploadField(serializers.FileField):
    """A file in a multipart body, described as binary rather than a URL."""


class StatementUploadSerializer(serializers.Serializer[Any]):
    file = _UploadField(
        help_text="The statement as the bank exported it. Its name is used to tell the format."
    )
    connection = serializers.IntegerField(
        required=False,
        min_value=1,
        max_value=2**63 - 1,
        help_text="A file-import connection to put accounts the file names for the first time.",
    )
    new_institution = serializers.CharField(
        required=False,
        allow_blank=True,
        help_text="Or a name for a new institution, and a connection for it, to put them in.",
    )


class ImportResultSerializer(serializers.Serializer[Any]):
    format = serializers.CharField()
    connection_id = serializers.IntegerField()
    already_imported = serializers.BooleanField(
        help_text="The same bytes were uploaded before; nothing new was stored."
    )
    normalised = serializers.BooleanField(
        help_text="False when a sync was running: the next sync applies the file."
    )
    failed = serializers.BooleanField(
        help_text="Applying the file hit an error. It is stored, and the sync retries it."
    )
    counts = serializers.DictField(
        child=serializers.IntegerField(),
        help_text=(
            "rows, new, duplicates, too_old, pending_skipped, balances and accounts_created, "
            "plus any rejected_<reason> or other skip count the importer reported."
        ),
    )


class ImportErrorSerializer(serializers.Serializer[Any]):
    code = serializers.CharField(
        help_text=(
            "Why the file was refused: unknown_format, ambiguous_format, too_large, bad_file, "
            "balance_mismatch, no_accounts, no_valid_rows, only_pending, unknown_account or "
            "account_conflict."
        )
    )
    reason = serializers.CharField(
        allow_null=True,
        help_text=(
            "Only for account_conflict: other_connection, two_homes, no_connection, not_file, "
            "revoked, name_taken or name_too_long. Null otherwise."
        ),
    )
    detail = serializers.CharField(help_text="The sentence the admin shows for this refusal.")


def _refused(error: StatementError) -> Response:
    body = {
        "code": error.code,
        "reason": error.reason or None,
        "detail": import_error_message(error),
    }
    http_status: int = status.HTTP_400_BAD_REQUEST
    if error.code == "too_large":
        http_status = status.HTTP_413_REQUEST_ENTITY_TOO_LARGE
    return Response(ImportErrorSerializer(body).data, status=http_status)


def _declared_length(request: Request) -> int | None:
    try:
        return int(request.META.get("CONTENT_LENGTH") or "")
    except ValueError:
        return None


class ImportView(APIView):
    parser_classes = [MultiPartParser]

    @extend_schema(
        request=StatementUploadSerializer,
        responses={
            201: OpenApiResponse(ImportResultSerializer, description="Imported."),
            200: OpenApiResponse(
                ImportResultSerializer,
                description="The same bytes were imported before (`already_imported`).",
            ),
            400: OpenApiResponse(
                ImportErrorSerializer,
                description=(
                    "The file was refused, and nothing was stored. A form without a file, or "
                    "with a connection that isn't a number, gets field errors instead."
                ),
            ),
            413: OpenApiResponse(
                ImportErrorSerializer,
                description="The file is over 5 MB. The code is `too_large`.",
            ),
        },
        operation_id="import_statement",
        summary="Upload a statement file",
        description=(
            "Imports a statement file (MT940, a card CSV or a PDF statement) as the admin "
            "upload does. The format is told from the file and its name. Accounts the file "
            "names for the first time go into `connection` or a new institution called "
            "`new_institution`; with neither, the upload is refused as `unknown_account`, so "
            "ask where they go and upload again. Answers 201 for a new file and 200 when the "
            "same bytes were uploaded before."
        ),
    )
    def post(self, request: Request) -> Response:
        declared = _declared_length(request)
        if declared is not None and declared > settings.IMPORT_MAX_BYTES + _FORM_OVERHEAD:
            return _refused(StatementError("too_large"))
        form = StatementUploadSerializer(data=request.data)
        form.is_valid(raise_exception=True)
        upload = form.validated_data["file"]
        if upload.size > settings.IMPORT_MAX_BYTES:
            # Without a Content-Length, this is the first point the size is known.
            return _refused(StatementError("too_large"))
        try:
            result = import_statement(
                filename=upload.name,
                data=upload.read(),
                connection_id=form.validated_data.get("connection"),
                new_institution=form.validated_data.get("new_institution", "").strip(),
            )
        except StatementError as exc:
            return _refused(exc)
        return Response(
            ImportResultSerializer(result).data,
            status=status.HTTP_200_OK if result.already_imported else status.HTTP_201_CREATED,
        )
