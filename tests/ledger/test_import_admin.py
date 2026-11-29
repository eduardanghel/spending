import io
from datetime import datetime
from pathlib import Path

import pytest
from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import InMemoryUploadedFile, SimpleUploadedFile
from django.test import Client, override_settings
from django.utils.html import escape

from connections.domain.statements import StatementError
from connections.models import Connection, ConnectorType, Institution, RawRecord
from ledger.forms import GENERIC_IMPORT_ERROR, IMPORT_ERRORS
from ledger.models import Transaction
from ledger.services.imports import ImportResult

pytestmark = pytest.mark.django_db

URL = "/admin/ledger/transaction/import/"
FIXTURES = Path(__file__).parent.parent / "fixtures" / "mt940"


@pytest.fixture
def staff(client: Client) -> Client:
    user = get_user_model().objects.create_superuser("staff", "staff@example.com", "pw")
    client.force_login(user)
    return client


def _upload(name: str) -> SimpleUploadedFile:
    return SimpleUploadedFile(name, (FIXTURES / name).read_bytes())


def _connection(name: str, connector_type: str = ConnectorType.FILE) -> Connection:
    institution = Institution.objects.create(name=name, country="CH", connector_type=connector_type)
    return Connection.objects.create(institution=institution, status="active")


@pytest.fixture(autouse=True)
def fixed_now(monkeypatch: pytest.MonkeyPatch) -> None:
    from django.utils import timezone

    fixed = datetime.fromisoformat("2026-11-15T12:00:00+00:00")
    monkeypatch.setattr(timezone, "now", lambda: fixed)


def test_get_lists_only_file_connections(staff: Client) -> None:
    _connection("Statement Bank")
    _connection("Live Bank", "banksync")
    response = staff.get(URL)
    assert response.status_code == 200
    body = response.content.decode()
    assert "Statement Bank" in body
    assert "Live Bank" not in body


def test_post_imports_with_new_institution(staff: Client) -> None:
    response = staff.post(URL, {"file": _upload("statement.mt940"), "new_institution": "Alpine"})
    body = response.content.decode()
    assert response.status_code == 200
    assert "5 new" in body
    assert "0 duplicates" in body
    assert "FX and transfers run at the next sync" in body
    assert Transaction.objects.count() == 5


def test_second_upload_says_already_imported(staff: Client) -> None:
    staff.post(URL, {"file": _upload("statement.mt940"), "new_institution": "Alpine"})
    connection = Connection.objects.get()
    response = staff.post(URL, {"file": _upload("statement.mt940"), "connection": connection.pk})
    record = RawRecord.objects.get()
    page = response.content.decode()
    assert "already imported" in page
    assert f"record {record.pk}" in page
    assert "15 Nov 2026 12:00" in page


def test_bad_balance_is_refused_and_stores_nothing(staff: Client) -> None:
    response = staff.post(URL, {"file": _upload("bad_balance.mt940"), "new_institution": "Alpine"})
    assert "The balances in this file don&#x27;t add up" in response.content.decode()
    assert RawRecord.objects.count() == 0
    assert Institution.objects.count() == 0
    assert Transaction.objects.count() == 0


def test_connection_and_new_name_together_is_a_form_error(staff: Client) -> None:
    connection = _connection("Statement Bank")
    response = staff.post(
        URL,
        {"file": _upload("statement.mt940"), "connection": connection.pk, "new_institution": "X"},
    )
    assert response.status_code == 200
    assert response.context["form"].errors
    assert RawRecord.objects.count() == 0


def test_institution_name_is_escaped(staff: Client) -> None:
    _connection("<b>Bold</b> Bank")
    body = staff.get(URL).content.decode()
    assert "<b>Bold</b>" not in body
    assert "&lt;b&gt;Bold&lt;/b&gt;" in body


def test_not_admin_is_403() -> None:
    with override_settings(
        MIDDLEWARE=[
            "django.contrib.sessions.middleware.SessionMiddleware",
            "django.contrib.auth.middleware.AuthenticationMiddleware",
            "django.contrib.messages.middleware.MessageMiddleware",
            "spending.iap.IapAuthMiddleware",
        ],
        IAP_AUDIENCE="/projects/123/locations/europe-west2/services/admin",
        ROOT_URLCONF="tests.urlconfs.admin_iap",
    ):
        assert Client().get(URL).status_code == 403


def test_busy_sync_message(staff: Client, monkeypatch: pytest.MonkeyPatch) -> None:
    result = ImportResult("mt940", 1, 1, False, False, {"rows": 3, "new": 0})
    monkeypatch.setattr("ledger.forms.import_statement", lambda **kw: result)
    body = staff.post(URL, {"file": _upload("statement.mt940"), "new_institution": "A"})
    text = body.content.decode()
    assert "A sync is running, so this file waits for a sync to apply it" in text
    assert "will apply this file" not in text


def test_page_says_excel_resaves_are_refused(staff: Client) -> None:
    text = staff.get(URL).content.decode()
    assert "Upload CSV files as the bank exported them" in text


@pytest.mark.parametrize(
    ("reason", "sentence"),
    [
        ("other_connection", "already belongs to another connection"),
        ("two_homes", "Choose an existing connection or a new name, not both."),
        ("no_connection", "The chosen connection doesn&#x27;t exist."),
        ("not_file", "isn&#x27;t a file import"),
        ("revoked", "is revoked"),
        ("name_taken", "already exists"),
        ("name_too_long", "is too long"),
        ("", "This file can&#x27;t go into that connection."),
    ],
)
def test_each_conflict_reason_has_its_own_sentence(
    staff: Client, monkeypatch: pytest.MonkeyPatch, reason: str, sentence: str
) -> None:
    def refuse(**kw: object) -> ImportResult:
        raise StatementError("account_conflict", reason)

    monkeypatch.setattr("ledger.forms.import_statement", refuse)
    body = staff.post(URL, {"file": _upload("statement.mt940"), "new_institution": "A"})
    assert sentence in body.content.decode()


def test_revoked_connection_upload_names_the_status(staff: Client) -> None:
    connection = _connection("Statement Bank")
    Connection.objects.filter(pk=connection.pk).update(status="revoked")
    response = staff.post(URL, {"file": _upload("statement.mt940"), "connection": connection.pk})
    assert "This connection is revoked" in response.content.decode()
    assert RawRecord.objects.count() == 0


def test_rejected_and_other_counts_are_listed(
    staff: Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    counts = {"rows": 9, "new": 1, "rejected_bad_date": 2, "activity_ignored": 4, "zero_thing": 0}
    result = ImportResult("mt940", 1, 1, False, True, counts)
    monkeypatch.setattr("ledger.forms.import_statement", lambda **kw: result)
    body = staff.post(URL, {"file": _upload("statement.mt940"), "new_institution": "A"})
    text = body.content.decode()
    assert "2 rejected: bad_date" in text
    assert "4 activity ignored" in text
    assert "zero thing" not in text


def test_unknown_error_code_uses_generic_sentence(
    staff: Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(**kw: object) -> ImportResult:
        raise StatementError("brand_new_code")

    monkeypatch.setattr("ledger.forms.import_statement", boom)
    body = staff.post(URL, {"file": _upload("statement.mt940"), "new_institution": "A"})
    assert escape(GENERIC_IMPORT_ERROR) in body.content.decode()


def test_a_card_file_with_every_row_rejected_says_so_and_stores_nothing(staff: Client) -> None:
    data = (FIXTURES.parent / "ubs_card_csv" / "all_rejected.csv").read_bytes()
    upload = SimpleUploadedFile("card.csv", data)
    body = staff.post(URL, {"file": upload, "new_institution": "Card Bank"}).content.decode()
    assert escape(IMPORT_ERRORS["no_valid_rows"]) in body
    assert IMPORT_ERRORS["no_valid_rows"] != GENERIC_IMPORT_ERROR
    assert not Institution.objects.filter(name="Card Bank").exists()
    assert not RawRecord.objects.exists()


def test_a_card_file_of_only_pending_rows_says_so(staff: Client) -> None:
    lines = (FIXTURES.parent / "swisscard_csv" / "card.csv").read_bytes().splitlines(True)
    upload = SimpleUploadedFile("card.csv", lines[0] + lines[4])
    body = staff.post(URL, {"file": upload, "new_institution": "Card Bank"}).content.decode()
    assert escape(IMPORT_ERRORS["only_pending"]) in body
    assert IMPORT_ERRORS["only_pending"] != GENERIC_IMPORT_ERROR
    assert not Institution.objects.filter(name="Card Bank").exists()


def test_staff_without_add_permission_is_403(client: Client) -> None:
    user = get_user_model().objects.create_user("viewer", "v@example.com", "pw", is_staff=True)
    client.force_login(user)
    assert client.get(URL).status_code == 403


def test_failed_normalise_says_so(staff: Client, monkeypatch: pytest.MonkeyPatch) -> None:
    result = ImportResult("mt940", 1, 1, False, False, {"rows": 3, "new": 0}, failed=True)
    monkeypatch.setattr("ledger.forms.import_statement", lambda **kw: result)
    body = staff.post(URL, {"file": _upload("statement.mt940"), "new_institution": "A"})
    text = body.content.decode()
    assert "next sync will retry it" in text
    assert "A sync is running" not in text


def test_over_cap_upload_is_refused_without_reading(
    staff: Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    upload = io.BytesIO(b"x" * 20)
    upload.name = "big.sta"

    def no_read(*args: object) -> bytes:
        raise AssertionError("the upload was read")

    monkeypatch.setattr(InMemoryUploadedFile, "read", no_read)
    with override_settings(IMPORT_MAX_BYTES=10):
        response = staff.post(URL, {"file": upload, "new_institution": "A"})
    assert "This file is too large to import." in response.content.decode()
    assert RawRecord.objects.count() == 0


def test_long_institution_name_is_a_form_error(staff: Client) -> None:
    long_name = "x" * (Institution._meta.get_field("name").max_length + 1)  # type: ignore[operator]
    response = staff.post(URL, {"file": _upload("statement.mt940"), "new_institution": long_name})
    assert response.status_code == 200
    assert response.context["form"].errors
    assert Institution.objects.count() == 0
