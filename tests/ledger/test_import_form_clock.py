"""The admin import form takes the import time, so a test's dates don't age out."""

from datetime import UTC, datetime

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.utils import timezone

from connections.models import RawRecord
from ledger.forms import ImportForm
from tests.acceptance import test_imports
from tests.acceptance.statements import NOW, STATEMENTS_DIR

pytestmark = pytest.mark.django_db(transaction=True)


def test_form_passes_the_import_time_to_the_record() -> None:
    data = (STATEMENTS_DIR / "overlap_in_one.mt940").read_bytes()
    upload = SimpleUploadedFile("overlap_in_one.mt940", data)
    form = ImportForm({"new_institution": "Clock test"}, {"file": upload})
    assert form.is_valid(), form.errors

    result = form.run(now=NOW)

    record = RawRecord.objects.get(connection_id=result.connection_id)
    assert record.fetched_at == NOW
    assert result.counts.get("too_old", 0) == 0


def test_overlap_acceptance_test_does_not_depend_on_today(monkeypatch: pytest.MonkeyPatch) -> None:
    """In 2028 the October 2026 rows are older than 12 months, unless the test pins its clock."""
    monkeypatch.setattr(timezone, "now", lambda: datetime(2028, 6, 1, 12, tzinfo=UTC))
    test_imports.test_mt940_overlapping_statements_on_staging(connection)
