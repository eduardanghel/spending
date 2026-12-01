"""Statement imports on staging: the MT940 fixtures through the import service and every
stage after it, and the admin import page behind IAP.

The rows go into a throwaway file institution that is deleted afterwards. The fixtures are
synthetic, so failures may print their values.
"""

import hashlib
import io
import os
from datetime import date
from typing import Any

import pytest
from django.db.backends.base.base import BaseDatabaseWrapper

from tests.acceptance.conftest import Fetch
from tests.acceptance.scenario import failed_stages
from tests.acceptance.statements import (
    NOW,
    STATEMENTS_DIR,
    Throwaway,
    plant_pre_210_rows,
    retry_while_sync_locked,
    statement_account_ids,
    throwaway_import,
)

_VOLATILE = frozenset({"created_at", "updated_at"})


def _state(throwaway: Throwaway) -> dict[str, list[tuple[Any, ...]]]:
    """Every column a stage may write on the import's rows and snapshots (ids included)."""
    state = {}
    for kind in ("transactions", "snapshots", "transfer_pairs", "refund_links"):
        qs = throwaway.rows()[kind]
        names = [f.attname for f in qs.model._meta.concrete_fields if f.name not in _VOLATILE]
        state[kind] = list(qs.order_by("id").values_list(*names))
    return state


def _total(txns: Any) -> int:
    from django.db.models import Sum

    return int(txns.aggregate(total=Sum("amount"))["total"] or 0)


def test_mt940_import_on_staging(db_connection: BaseDatabaseWrapper) -> None:
    from ledger.pipeline import Stage, StageContext
    from ledger.services.imports import import_statement
    from ledger.stages import FlowKindStage, FxStage, NormaliseStage, TransfersStage

    if os.environ.get("ENVIRONMENT") == "prod":
        pytest.skip("the import check writes rows, so it never runs on prod")
    statement = (STATEMENTS_DIR / "statement.mt940").read_bytes()
    overlap = (STATEMENTS_DIR / "overlap.mt940").read_bytes()
    two = (STATEMENTS_DIR / "two_accounts.mt940").read_bytes()
    keys = statement_account_ids("two_accounts.mt940", two)
    assert keys[0] == statement_account_ids("statement.mt940", statement)[0]
    quiet = keys[1]  # the account with no movements

    with throwaway_import(keys) as throwaway:
        first = import_statement(
            filename="statement.mt940",
            data=statement,
            new_institution=throwaway.institution,
            now=NOW,
        )
        assert not first.already_imported, first
        ctx = StageContext(connection_ids=(first.connection_id,))
        # The inline normalise is skipped if a sync held the lock, so run the stage too.
        assert failed_stages([NormaliseStage().run(ctx)]) == []
        rows = throwaway.rows()
        txns = rows["transactions"]
        assert sorted(txns.values_list("external_id", flat=True)) == [
            f"REF000{n}" for n in range(1, 6)
        ]
        snapshots = list(rows["snapshots"].values_list("as_of", "amount", "currency"))
        assert snapshots == [(date(2026, 10, 31), 314985, "CHF")]

        again = import_statement(
            filename="statement.mt940", data=statement, connection_id=first.connection_id, now=NOW
        )
        assert again.already_imported, again
        assert again.record_id == first.record_id, (again, first)

        # Under a new institution name it's still the same file, not a conflict.
        renamed = Throwaway(f"{throwaway.institution}-renamed")
        try:
            moved = import_statement(
                filename="statement.mt940",
                data=statement,
                new_institution=renamed.institution,
                now=NOW,
            )
            assert (moved.already_imported, moved.record_id, moved.connection_id) == (
                True,
                first.record_id,
                first.connection_id,
            ), (moved, first)
            assert renamed.leftovers() == {}
        finally:
            for leftover in renamed.rows().values():
                leftover.delete()

        # No connection named: the file's account is already known, so it finds its home.
        more = import_statement(filename="overlap.mt940", data=overlap, now=NOW)
        assert (more.already_imported, more.connection_id) == (False, first.connection_id)
        assert more.counts["duplicates"] == 3, more.counts
        assert more.counts["new"] == 1, more.counts
        assert more.counts["rows"] == 4, more.counts
        assert failed_stages([NormaliseStage().run(ctx)]) == []
        assert txns.count() == 6
        assert txns.filter(external_id="REF0006").count() == 1
        assert _total(txns) == 213785

        later: list[Stage] = [FxStage(), TransfersStage(), FlowKindStage()]
        assert failed_stages([stage.run(ctx) for stage in later]) == []
        unconverted = list(
            txns.filter(amount_reporting__isnull=True).values_list("external_id", "booked_on")
        )
        assert unconverted == []

        before = _state(throwaway)
        rerun = NormaliseStage().run(
            StageContext(connection_ids=ctx.connection_ids, since=date(2026, 10, 1))
        )
        assert failed_stages([rerun]) == []
        assert rerun.counts["records"] == 2, rerun.counts
        assert _state(throwaway) == before

        # Two accounts in one file, one of them quiet: its balance is written all the same.
        both = import_statement(filename="two_accounts.mt940", data=two, now=NOW)
        assert (both.already_imported, both.connection_id) == (False, first.connection_id)
        assert both.counts["new"] == 1 and both.counts["accounts_created"] == 1, both.counts
        assert failed_stages([NormaliseStage().run(ctx)]) == []
        assert not txns.filter(account__external_id=quiet).exists()
        quiet_snapshots = rows["snapshots"].filter(account__external_id=quiet)
        assert list(quiet_snapshots.values_list("as_of", "amount", "currency")) == [
            (date(2026, 11, 10), 25000, "CHF")
        ]

    assert throwaway.leftovers() == {}


def test_revoked_file_connection_refused_on_staging(db_connection: BaseDatabaseWrapper) -> None:
    from connections.domain.statements import StatementError
    from connections.models import Connection, ConnectorType, Institution, RawRecord
    from ledger.domain.import_messages import import_error_message
    from ledger.services.imports import import_statement

    if os.environ.get("ENVIRONMENT") == "prod":
        pytest.skip("the import check writes rows, so it never runs on prod")
    statement = (STATEMENTS_DIR / "statement.mt940").read_bytes()

    with throwaway_import(statement_account_ids("statement.mt940", statement)) as throwaway:
        # A file seen before comes back already_imported before the revoked check runs.
        digest = hashlib.sha256(statement).hexdigest()
        others = RawRecord.objects.filter(kind=RawRecord.Kind.FILE, content_hash=digest)
        assert not others.exists(), (
            f"file records {list(others.values_list('id', 'connection_id'))} (id, connection) "
            "already hold statement.mt940, so the upload would be reported already_imported "
            "and never reach the revoked check; a test that imported it didn't clean up"
        )
        institution = Institution.objects.create(
            name=throwaway.institution, connector_type=ConnectorType.FILE
        )
        connection = Connection.objects.create(
            institution=institution, status=Connection.Status.ACTIVE
        )
        Connection.objects.filter(pk=connection.pk).update(status=Connection.Status.REVOKED)

        with pytest.raises(StatementError) as refused:
            import_statement(
                filename="statement.mt940", data=statement, connection_id=connection.pk, now=NOW
            )

        assert (refused.value.code, refused.value.reason) == ("account_conflict", "revoked")
        assert "is revoked" in import_error_message(refused.value)
        rows = throwaway.rows()
        assert not rows["raw_records"].exists() and not rows["accounts"].exists()

    assert throwaway.leftovers() == {}


def test_mt940_reused_reference_on_staging(db_connection: BaseDatabaseWrapper) -> None:
    """A reference unique in a monthly file but repeated in a longer export books once."""
    from ledger.pipeline import StageContext
    from ledger.services.imports import import_statement
    from ledger.stages import NormaliseStage

    if os.environ.get("ENVIRONMENT") == "prod":
        pytest.skip("the import check writes rows, so it never runs on prod")
    monthly = (STATEMENTS_DIR / "reused_monthly.mt940").read_bytes()
    export = (STATEMENTS_DIR / "reused_export.mt940").read_bytes()
    keys = statement_account_ids("reused_export.mt940", export)
    assert keys == statement_account_ids("reused_monthly.mt940", monthly)

    with throwaway_import(keys) as throwaway:
        first = import_statement(
            filename="reused_monthly.mt940",
            data=monthly,
            new_institution=throwaway.institution,
            now=NOW,
        )
        ctx = StageContext(connection_ids=(first.connection_id,))
        assert failed_stages([NormaliseStage().run(ctx)]) == []
        longer = import_statement(filename="reused_export.mt940", data=export, now=NOW)
        assert (longer.already_imported, longer.connection_id) == (False, first.connection_id)
        assert (longer.counts["rows"], longer.counts["new"], longer.counts["duplicates"]) == (
            4,
            2,
            2,
        ), longer.counts
        assert failed_stages([NormaliseStage().run(ctx)]) == []

        txns = throwaway.rows()["transactions"]
        bakery = txns.filter(booked_on=date(2026, 10, 5), amount=-4550)
        assert list(bakery.values_list("external_id", flat=True)) == ["REF0003"]
        assert txns.count() == 4
        assert _total(txns) == 241250  # the export's own rows, each once

        before = _state(throwaway)
        rerun = NormaliseStage().run(
            StageContext(connection_ids=ctx.connection_ids, since=date(2026, 9, 1))
        )
        assert failed_stages([rerun]) == []
        assert _state(throwaway) == before

    assert throwaway.leftovers() == {}


def test_mt940_overlapping_statements_on_staging(db_connection: BaseDatabaseWrapper) -> None:
    """One file with two overlapping statements, through the admin import form, books each
    real transaction once, and a re-normalise doesn't add any."""
    from django.core.files.uploadedfile import SimpleUploadedFile

    from ledger.forms import ImportForm
    from ledger.pipeline import StageContext
    from ledger.stages import NormaliseStage

    if os.environ.get("ENVIRONMENT") == "prod":
        pytest.skip("the import check writes rows, so it never runs on prod")
    data = (STATEMENTS_DIR / "overlap_in_one.mt940").read_bytes()
    keys = statement_account_ids("overlap_in_one.mt940", data)

    with throwaway_import(keys) as throwaway:
        upload = SimpleUploadedFile("overlap_in_one.mt940", data)
        form = ImportForm({"new_institution": throwaway.institution}, {"file": upload})
        assert form.is_valid(), form.errors
        # Pin the import time: as of today the fixture's October 2026 rows age out of the
        # 12 months kept, and the test would fail from October 2027.
        result = form.run(now=NOW)
        assert not result.already_imported, result
        assert result.counts.get("too_old", 0) == 0, result.counts
        assert (result.counts["rows"], result.counts["new"]) == (4, 4), result.counts
        ctx = StageContext(connection_ids=(result.connection_id,))
        assert failed_stages([NormaliseStage().run(ctx)]) == []

        txns = throwaway.rows()["transactions"]
        bookings = sorted(txns.values_list("booked_on", "amount", "external_id"))
        assert bookings == [
            (date(2026, 10, 2), 250000, "REF0101"),
            (date(2026, 10, 5), -4550, None),
            (date(2026, 10, 10), -30000, "REF0103"),
            (date(2026, 10, 12), -1800, None),  # a different booking that reuses REF0102
        ]
        assert _total(txns) == 213650

        before = _state(throwaway)
        rerun = NormaliseStage().run(
            StageContext(connection_ids=ctx.connection_ids, since=date(2026, 10, 1))
        )
        assert failed_stages([rerun]) == []
        assert _state(throwaway) == before

    assert throwaway.leftovers() == {}


@pytest.mark.parametrize(
    ("name", "copies", "rows", "total"),
    [("overlap_in_one.mt940", 2, 4, 213650), ("overlap_shifted.mt940", 1, 3, 240900)],
    ids=["overlap_copies", "shifted_occurrence"],
)
def test_mt940_copies_command_on_staging(
    db_connection: BaseDatabaseWrapper, name: str, copies: int, rows: int, total: int
) -> None:
    """Rows a pre-#210 read booked are found without changing anything, and removed with
    `--apply`, leaving what a single import of the file books."""
    from django.core.management import call_command

    from ledger.services.imports import import_statement

    if os.environ.get("ENVIRONMENT") == "prod":
        pytest.skip("the copies check writes and deletes rows, so it never runs on prod")
    data = (STATEMENTS_DIR / name).read_bytes()
    keys = statement_account_ids(name, data)

    with throwaway_import(keys) as throwaway:
        result = import_statement(
            filename=name, data=data, new_institution=throwaway.institution, now=NOW
        )
        txns = throwaway.rows()["transactions"]
        single = sorted(txns.values_list("id", "dedupe_hash"))
        assert (len(single), _total(txns)) == (rows, total)
        # Booked as the normaliser before #210 would have, for this same stored file.
        planted = plant_pre_210_rows(result.record_id)
        assert len(planted) == copies, planted
        connection = str(result.connection_id)

        before = _state(throwaway)
        report = io.StringIO()
        call_command("mt940_copies", "--connection", connection, stdout=report)
        lines = report.getvalue().splitlines()
        assert f"connection={connection} files=1 copies={copies} held=0 unreadable=False" in lines
        assert lines[-1].startswith("report only: nothing was removed"), lines
        assert _state(throwaway) == before

        applied = io.StringIO()
        args = ("mt940_copies", "--connection", connection, "--apply")
        retry_while_sync_locked(lambda: call_command(*args, stdout=applied))
        lines = applied.getvalue().splitlines()
        assert f"removed transactions={copies} transfer_pairs=0 refund_links=0" in lines, lines
        assert sorted(txns.values_list("id", "dedupe_hash")) == single
        assert (txns.count(), _total(txns)) == (rows, total)

    assert throwaway.leftovers() == {}


def test_card_csvs_on_staging(db_connection: BaseDatabaseWrapper) -> None:
    from django.conf import settings

    from ledger.pipeline import StageContext
    from ledger.services.imports import import_statement
    from ledger.stages import FxStage, NormaliseStage

    if os.environ.get("ENVIRONMENT") == "prod":
        pytest.skip("the import check writes rows, so it never runs on prod")
    if settings.REPORTING_CURRENCY != "GBP":
        pytest.skip("the card fixtures have GBP purchases, so the card-amount check needs GBP")
    files = {
        name: (STATEMENTS_DIR / name).read_bytes() for name in ("ubs_card.csv", "swisscard.csv")
    }
    keys = [key for name, data in files.items() for key in statement_account_ids(name, data)]

    with throwaway_import(keys) as throwaway:
        first = import_statement(
            filename="ubs_card.csv",
            data=files["ubs_card.csv"],
            new_institution=throwaway.institution,
            now=NOW,
        )
        second = import_statement(
            filename="swisscard.csv",
            data=files["swisscard.csv"],
            connection_id=first.connection_id,
            now=NOW,
        )
        assert not first.already_imported and not second.already_imported, (first, second)
        ctx = StageContext(connection_ids=(first.connection_id,))
        assert failed_stages([NormaliseStage().run(ctx), FxStage().run(ctx)]) == []

        txns = throwaway.rows()["transactions"]
        in_reporting = txns.filter(original_currency=settings.REPORTING_CURRENCY)
        assert in_reporting.exists(), "no row in the reporting currency, so the check is vacuous"
        for txn in in_reporting:
            assert txn.amount_reporting == txn.original_amount, txn.external_id
            assert txn.fx_source == "card", txn.external_id
        assert not txns.filter(amount_reporting__isnull=True).exists()

        totals = {"ubs_card.csv": 22100, "swisscard.csv": -540}
        by_file = dict(zip(files, keys, strict=True))
        assert {
            name: _total(txns.filter(account__external_id=by_file[name])) for name in files
        } == (totals)
        before = txns.count()
        for name, data in files.items():
            again = import_statement(
                filename=name, data=data, connection_id=first.connection_id, now=NOW
            )
            assert again.already_imported, again
        assert txns.count() == before
        assert _total(txns) == sum(totals.values())

    assert throwaway.leftovers() == {}


def test_card_file_with_every_row_rejected_is_refused_on_staging(
    db_connection: BaseDatabaseWrapper,
) -> None:
    from connections.domain.statements import StatementError
    from connections.models import RawRecord
    from ledger.services.imports import import_statement

    if os.environ.get("ENVIRONMENT") == "prod":
        pytest.skip("the import check would write rows if it failed, so it never runs on prod")
    # The UBS card fixture with neither a debit nor a credit on any row: every row is bad.
    lines = (STATEMENTS_DIR / "ubs_card.csv").read_bytes().decode("latin-1").split("\n")
    rows = [line for line in lines[2:] if line[:1].isdigit()]
    assert rows, "the fixture has no rows to break, so the check is vacuous"
    broken = [";".join([*cells[:10], "", "", cells[12]]) for cells in (r.split(";") for r in rows)]
    data = "\n".join([*lines[:2], *broken, ""]).encode("latin-1")
    digest = hashlib.sha256(data).hexdigest()

    with throwaway_import([]) as throwaway:
        with pytest.raises(StatementError) as refused:
            import_statement(
                filename="ubs_card.csv", data=data, new_institution=throwaway.institution, now=NOW
            )
        assert refused.value.code == "no_valid_rows"
        assert throwaway.leftovers() == {}
        assert not RawRecord.objects.filter(content_hash=digest).exists()


def test_card_file_with_an_all_rejected_account_counts_it_on_staging(
    db_connection: BaseDatabaseWrapper,
) -> None:
    from connections.models import Connection
    from ledger.services.imports import import_statement

    if os.environ.get("ENVIRONMENT") == "prod":
        pytest.skip("the import check writes rows, so it never runs on prod")
    # The UBS card fixture plus a second account whose one row has neither a debit nor a
    # credit. That account keeps no rows, so it isn't imported, but its rejection counts.
    lines = (STATEMENTS_DIR / "ubs_card.csv").read_bytes().decode("latin-1").split("\n")
    first = next(n for n, line in enumerate(lines) if line[:1].isdigit())
    cells = lines[first].split(";")
    other = ";".join(["9999 8888 7777", *cells[1:10], "", "", cells[12]])
    data = "\n".join([*lines[:first], other, *lines[first:]]).encode("latin-1")
    keys = statement_account_ids("ubs_card.csv", data)
    assert len(keys) == 1, keys

    with throwaway_import(keys) as throwaway:
        result = import_statement(
            filename="ubs_card.csv", data=data, new_institution=throwaway.institution, now=NOW
        )
        assert not result.already_imported, result
        assert result.counts.get("rejected_bad_row") == 1, result.counts
        connection = Connection.objects.get(id=result.connection_id)
        assert connection.status == Connection.Status.ERROR, connection.status
        assert connection.last_error == "normalise:bad_row", connection.last_error
        assert connection.last_synced_at is None

    assert throwaway.leftovers() == {}


def test_pdf_imports_on_staging(db_connection: BaseDatabaseWrapper) -> None:
    from connections.models import Account
    from ledger.pipeline import StageContext
    from ledger.services.imports import import_statement
    from ledger.stages import FxStage, NormaliseStage

    if os.environ.get("ENVIRONMENT") == "prod":
        pytest.skip("the import check writes rows, so it never runs on prod")
    files = {name: (STATEMENTS_DIR / name).read_bytes() for name in ("alpian.pdf", "robinhood.pdf")}
    keys = [key for name, data in files.items() for key in statement_account_ids(name, data)]

    with throwaway_import(keys) as throwaway:
        first = import_statement(
            filename="alpian.pdf",
            data=files["alpian.pdf"],
            new_institution=throwaway.institution,
            now=NOW,
        )
        second = import_statement(
            filename="robinhood.pdf",
            data=files["robinhood.pdf"],
            connection_id=first.connection_id,
            now=NOW,
        )
        assert not first.already_imported and not second.already_imported, (first, second)
        ctx = StageContext(connection_ids=(first.connection_id,))
        assert failed_stages([NormaliseStage().run(ctx), FxStage().run(ctx)]) == []

        rows = throwaway.rows()
        accounts = rows["accounts"]
        robinhood = accounts.filter(type=Account.Type.BROKER)
        assert accounts.count() == 3 and robinhood.count() == 1, list(
            accounts.values_list("type", flat=True)
        )
        assert rows["transactions"].count() == 2
        alpian_keys = statement_account_ids("alpian.pdf", files["alpian.pdf"])
        alpian = accounts.filter(external_id__in=alpian_keys)
        assert sorted(alpian.values_list("currency", flat=True)) == ["CHF", "USD"]
        assert rows["transactions"].filter(account__in=alpian).count() == 2
        snapshots = rows["snapshots"]
        assert sorted(
            snapshots.filter(account__in=alpian).values_list("as_of", "amount", "currency"),
            key=lambda row: row[2],
        ) == [(date(2026, 10, 31), 12000, "CHF"), (date(2026, 10, 31), 1000, "USD")]
        assert snapshots.count() == 3
        assert list(
            snapshots.filter(account__in=robinhood).values_list("as_of", "amount", "currency")
        ) == [(date(2026, 10, 31), 123456, "USD")]
        assert not snapshots.filter(amount_reporting__isnull=True).exists()

    assert throwaway.leftovers() == {}


def test_import_page_behind_iap(fetch: Fetch, admin_url: str) -> None:
    resp = fetch(admin_url + "/admin/ledger/transaction/import/", follow_redirects=False)
    headers = {k.lower(): v for k, v in resp.headers.items()}
    if resp.status == 302:
        assert "accounts.google.com" in headers.get("location", "")
    else:
        source = "IAP" if headers.get("x-goog-iap-generated-response") else "the service"
        assert resp.status in (401, 403), (
            f"unexpected status {resp.status} from {source}: {str(resp.body)[:200]}"
        )
    assert "Django administration" not in str(resp.body)
