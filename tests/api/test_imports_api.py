"""POST /api/v1/imports: the share extension's statement upload (M5 spec S4.2)."""

import io
import logging
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
from django.conf import settings
from django.core.files.uploadedfile import InMemoryUploadedFile, SimpleUploadedFile
from django.test import override_settings
from rest_framework.test import APIClient

from connections.connectors import files
from connections.connectors.files.mt940 import MT940_IMPORTER
from connections.domain.statements import StatementError
from connections.models import Connection, Institution, RawRecord
from ledger.domain.import_messages import ACCOUNT_CONFLICTS, IMPORT_ERRORS
from ledger.models import Transaction
from ledger.services.imports import ImportResult
from tests.api.conftest import CheckedClient, check_body
from tests.factories import ConnectionFactory

pytestmark = [pytest.mark.django_db, pytest.mark.urls("tests.urlconfs.api")]

URL = "/api/v1/imports"
FIXTURES = Path(__file__).parents[1] / "fixtures"
STATEMENT = (FIXTURES / "mt940" / "statement.mt940").read_bytes()
# Names a bank and an IBAN, as a real export's filename can.
TELLING_NAME = "UBS-CH9300762011623852957-october.sta"
MALFORMED_ROW = (
    b":20:X\n:25:CH9300762011623852957\n:60F:C261001CHF1000,00\n"
    b":61:Sampleton Florist 77,10\n:62F:C261001CHF1000,00\n"
)


@pytest.fixture(autouse=True)
def fixed_now(monkeypatch: pytest.MonkeyPatch) -> None:
    # The fixture's rows are October 2026; the 12 months kept are counted from now.
    from django.utils import timezone

    fixed = datetime.fromisoformat("2026-11-15T12:00:00+00:00")
    monkeypatch.setattr(timezone, "now", lambda: fixed)


def _upload(client: APIClient, data: bytes, name: str = "october.sta", **fields: Any) -> Any:
    response = client.post(URL, {"file": SimpleUploadedFile(name, data), **fields})
    check_body(response)
    return response


def _file_connection(name: str = "Statement Bank") -> Connection:
    return ConnectionFactory.create(
        institution__name=name, institution__country="CH", institution__connector_type="file"
    )


def test_new_file_answers_201_with_counts(api_client: CheckedClient) -> None:
    response = _upload(api_client, STATEMENT, new_institution="  Alpine  ")

    assert response.status_code == 201, response.content
    body = response.json()
    connection = Connection.objects.get()
    assert connection.institution.name == "Alpine"
    assert {k: v for k, v in body.items() if k != "counts"} == {
        "format": "mt940",
        "connection_id": connection.id,
        "already_imported": False,
        "normalised": True,
        "failed": False,
    }
    assert body["counts"]["rows"] == 5
    assert body["counts"]["new"] == 5
    assert body["counts"]["duplicates"] == 0
    assert body["counts"]["accounts_created"] == 1
    assert all(type(v) is int for v in body["counts"].values())
    assert Transaction.objects.count() == 5


def test_upload_into_an_existing_connection(api_client: CheckedClient) -> None:
    home = _file_connection()
    response = _upload(api_client, STATEMENT, connection=str(home.id))
    assert response.status_code == 201, response.content
    assert response.json()["connection_id"] == home.id


def test_same_bytes_answer_200_already_imported(api_client: CheckedClient) -> None:
    first = _upload(api_client, STATEMENT, new_institution="Alpine")
    assert first.status_code == 201

    again = _upload(api_client, STATEMENT, name="renamed.sta")

    assert again.status_code == 200, again.content
    body = again.json()
    assert body["already_imported"] is True
    assert body["connection_id"] == first.json()["connection_id"]
    assert body["counts"]["rows"] == 5
    assert RawRecord.objects.count() == 1
    assert Transaction.objects.count() == 5


def _ambiguous(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    monkeypatch.setattr(files, "IMPORTERS", (MT940_IMPORTER, MT940_IMPORTER))
    return {"data": STATEMENT, "new_institution": "Alpine"}


def _two_homes(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    home = _file_connection()
    return {"data": STATEMENT, "connection": str(home.id), "new_institution": "Alpine"}


def _revoked(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    home = _file_connection()
    Connection.objects.filter(pk=home.pk).update(status=Connection.Status.REVOKED)
    return {"data": STATEMENT, "connection": str(home.id)}


def _only_pending(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    lines = (FIXTURES / "swisscard_csv" / "card.csv").read_bytes().splitlines(True)
    return {"data": lines[0] + lines[4], "name": "card.csv", "new_institution": "Card Bank"}


def _plain(data: bytes, name: str = "october.sta") -> Callable[[pytest.MonkeyPatch], Any]:
    return lambda monkeypatch: {"data": data, "name": name, "new_institution": "Alpine"}


REFUSALS: list[tuple[str, str | None, Callable[[pytest.MonkeyPatch], dict[str, Any]]]] = [
    ("unknown_format", None, _plain(b"a,b\n1,2\n", "x.csv")),
    ("ambiguous_format", None, _ambiguous),
    (
        "bad_file",
        None,
        _plain(b":20:X\n:25:CH9300762011623852957\n:60F:C261001CHF1000,00\n:61:garbage\n"),
    ),
    ("balance_mismatch", None, _plain((FIXTURES / "mt940" / "bad_balance.mt940").read_bytes())),
    ("no_accounts", None, _plain(b":20:STMT2611\n:25:CH9300762011623852957\n:28C:1/1\n")),
    (
        "no_valid_rows",
        None,
        _plain((FIXTURES / "ubs_card_csv" / "all_rejected.csv").read_bytes(), "card.csv"),
    ),
    ("only_pending", None, _only_pending),
    ("unknown_account", None, lambda monkeypatch: {"data": STATEMENT}),
    ("account_conflict", "two_homes", _two_homes),
    ("account_conflict", "revoked", _revoked),
]


@pytest.mark.parametrize(
    ("code", "reason", "make"),
    REFUSALS,
    ids=[f"{code}-{reason}" if reason else code for code, reason, _ in REFUSALS],
)
def test_every_refusal_maps_to_400_with_code_and_detail(
    api_client: CheckedClient,
    monkeypatch: pytest.MonkeyPatch,
    code: str,
    reason: str | None,
    make: Callable[[pytest.MonkeyPatch], dict[str, Any]],
) -> None:
    case = make(monkeypatch)
    before = (RawRecord.objects.count(), Institution.objects.count())

    response = _upload(api_client, case.pop("data"), **case)

    assert response.status_code == 400, response.content
    # The sentence the admin shows: a conflict's own reason, otherwise the code's.
    detail = ACCOUNT_CONFLICTS[reason] if reason else IMPORT_ERRORS[code]
    assert response.json() == {"code": code, "reason": reason, "detail": detail}
    assert (RawRecord.objects.count(), Institution.objects.count()) == before


def test_every_refusal_code_has_a_case() -> None:
    codes = {code for code, _, _ in REFUSALS}
    assert codes == set(IMPORT_ERRORS) - {"too_large"}


def test_too_large_by_content_length_answers_413_without_reading(
    api_client: CheckedClient,
) -> None:
    # The claimed length is far more than the body sent: reading it would fail, so a 413
    # here proves the request was refused from the header alone.
    claimed = settings.IMPORT_MAX_BYTES * 2
    response = api_client.post(
        URL,
        {"file": SimpleUploadedFile("big.sta", STATEMENT), "new_institution": "Alpine"},
        CONTENT_LENGTH=str(claimed),
    )

    assert response.status_code == 413, response.content
    assert response.json() == {
        "code": "too_large",
        "reason": None,
        "detail": IMPORT_ERRORS["too_large"],
    }
    assert not RawRecord.objects.exists()
    assert not Institution.objects.exists()


def test_too_large_body_answers_413(api_client: CheckedClient) -> None:
    # One byte over the cap, with a Content-Length that the form overhead keeps under the
    # header check: the upload's own size refuses it.
    data = STATEMENT + b"\n" * (settings.IMPORT_MAX_BYTES + 1 - len(STATEMENT))

    response = _upload(api_client, data, new_institution="Alpine")

    assert response.status_code == 413, response.content
    assert response.json() == {
        "code": "too_large",
        "reason": None,
        "detail": IMPORT_ERRORS["too_large"],
    }
    assert not RawRecord.objects.exists()


def test_over_cap_upload_is_refused_before_reading(
    api_client: CheckedClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The form overhead keeps Content-Length under the header check, so the upload's own
    # size has to refuse it, without reading the file into memory.
    def no_read(*args: object) -> bytes:
        raise AssertionError("the upload was read")

    # A plain stream: the test client reads a SimpleUploadedFile to encode it.
    upload = io.BytesIO(b"x" * 20)
    upload.name = "big.sta"
    monkeypatch.setattr(InMemoryUploadedFile, "read", no_read)
    with override_settings(IMPORT_MAX_BYTES=10):
        response = api_client.post(URL, {"file": upload, "new_institution": "Alpine"})

    assert response.status_code == 413, response.content
    assert response.json() == {
        "code": "too_large",
        "reason": None,
        "detail": IMPORT_ERRORS["too_large"],
    }
    assert not RawRecord.objects.exists()


def test_importer_too_large_maps_to_413(
    api_client: CheckedClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A PDF importer refuses a file that inflates past the cap, after the size check.
    def refuse(**kw: object) -> ImportResult:
        raise StatementError("too_large")

    monkeypatch.setattr("ledger.api.imports.import_statement", refuse)
    response = _upload(api_client, b"%PDF-1.7", name="a.pdf", new_institution="Alpine")
    assert response.status_code == 413
    assert response.json()["code"] == "too_large"


def test_needs_access_token(anon_client: CheckedClient) -> None:
    response = _upload(anon_client, STATEMENT, new_institution="Alpine")
    assert response.status_code == 401
    assert not RawRecord.objects.exists()


def test_missing_file_is_a_400(api_client: CheckedClient) -> None:
    response = api_client.post(URL, {"new_institution": "Alpine"})
    assert response.status_code == 400
    assert "file" in response.json()


def test_json_body_is_refused(api_client: CheckedClient) -> None:
    response = api_client.post(URL, {"new_institution": "Alpine"}, format="json")
    assert response.status_code == 415


def test_logs_have_no_filename(api_client: CheckedClient, caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.INFO):
        imported = _upload(api_client, STATEMENT, name=TELLING_NAME, new_institution="Alpine")
        again = _upload(api_client, STATEMENT, name=TELLING_NAME)
        refused = _upload(api_client, b"a,b\n1,2\n", name=TELLING_NAME)
        # The MT940 parser logs a tag it can't read, value and all, unless told not to.
        malformed = _upload(api_client, MALFORMED_ROW, name=TELLING_NAME, new_institution="A")

    assert (imported.status_code, again.status_code) == (201, 200)
    assert (refused.status_code, malformed.status_code) == (400, 400)
    assert malformed.json()["code"] == "bad_file"
    # The importer's lines are there, so the check below looked at real output.
    assert "statement import: format mt940 size" in caplog.text
    assert "statement import refused: unknown_format" in caplog.text
    assert TELLING_NAME not in caplog.text
    assert "CH9300762011623852957" not in caplog.text
    for row_text in ("Corner Bakery", "45,50", "Sampleton", "77,10"):
        assert row_text not in caplog.text


def test_planned_file_has_no_imports() -> None:
    text = (Path(__file__).parents[2] / "openapi.planned.yaml").read_text()
    assert "/api/v1/imports" not in text
    assert "StatementUpload" not in text


def test_schema_describes_the_upload() -> None:
    import yaml

    doc = yaml.safe_load((Path(__file__).parents[2] / "openapi.yaml").read_text())
    op = doc["paths"]["/api/v1/imports"]["post"]
    assert op["operationId"] == "import_statement"
    body = op["requestBody"]
    assert body["required"] is True
    assert set(body["content"]) == {"multipart/form-data"}
    upload = doc["components"]["schemas"]["StatementUpload"]
    file = upload["properties"]["file"]
    assert (file["type"], file["format"]) == ("string", "binary")
    assert upload["required"] == ["file"]
    assert set(op["responses"]) >= {"200", "201", "400", "413"}
    result = doc["components"]["schemas"]["ImportResult"]
    assert set(result["properties"]) == {
        "format",
        "connection_id",
        "already_imported",
        "normalised",
        "failed",
        "counts",
    }
    assert result["properties"]["counts"]["additionalProperties"] == {"type": "integer"}
    error = doc["components"]["schemas"]["ImportError"]
    assert set(error["required"]) == {"code", "reason", "detail"}
    assert error["properties"]["reason"]["nullable"] is True
