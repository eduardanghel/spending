import dataclasses
import io
import logging
import threading
import time
from collections.abc import Iterator
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import psycopg
import pytest
from django.conf import settings
from django.core.management import CommandError, call_command
from django.db import connection as db_connection

from connections.connectors.files.mt940 import MT940_IMPORTER, Mt940Importer
from connections.domain.statements import (
    Rejected,
    Statement,
    StatementError,
    statement_account_id,
)
from connections.models import Account, BalanceSnapshot, Connection, Institution, RawRecord
from ledger.models import Transaction
from ledger.pipeline import NormaliseError, StageContext
from ledger.services import imports as imports_module
from ledger.services import normalise as normalise_module
from ledger.services.imports import ImportResult, import_statement
from ledger.services.normalise import normalise

pytestmark = pytest.mark.django_db

NOW = datetime(2026, 11, 15, 12, 0, tzinfo=UTC)
FIXTURES = Path(__file__).parents[1] / "fixtures" / "mt940"
STATEMENT = (FIXTURES / "statement.mt940").read_bytes()
OVERLAP = (FIXTURES / "overlap.mt940").read_bytes()
BAD_BALANCE = (FIXTURES / "bad_balance.mt940").read_bytes()
ONE_QUIET = (FIXTURES / "two_accounts.mt940").read_bytes()
ACCOUNT_ID = statement_account_id("mt940", "CH9300762011623852957")


def _first_import(name: str = "acc-UBS") -> ImportResult:
    return import_statement(filename="october.sta", data=STATEMENT, new_institution=name, now=NOW)


def _stored() -> tuple[int, int, int, int]:
    return (
        Institution.objects.count(),
        Connection.objects.count(),
        Account.objects.count(),
        RawRecord.objects.count(),
    )


def _code(exc: pytest.ExceptionInfo[StatementError]) -> str:
    return exc.value.code


def _conflict(exc: pytest.ExceptionInfo[StatementError]) -> str:
    """The reason of an `account_conflict` refusal."""
    assert exc.value.code == "account_conflict", exc.value
    return exc.value.reason


def test_first_import_needs_a_home() -> None:
    with pytest.raises(StatementError) as exc:
        import_statement(filename="october.sta", data=STATEMENT, now=NOW)
    assert _code(exc) == "unknown_account"
    assert not RawRecord.objects.exists()
    assert not Account.objects.exists()


def test_new_institution_created() -> None:
    result = _first_import()

    institution = Institution.objects.get(name="acc-UBS")
    assert institution.connector_type == "file"
    connection = Connection.objects.get(institution=institution)
    assert connection.status == "active"
    account = Account.objects.get(connection=connection)
    assert (account.external_id, account.name, account.currency, account.type) == (
        ACCOUNT_ID,
        "Account …2957",
        "CHF",
        "current",
    )
    assert Transaction.objects.filter(account=account).count() == 5
    assert result.format == "mt940"
    assert result.connection_id == connection.id
    assert result.normalised is True
    assert result.already_imported is False
    record = RawRecord.objects.get(kind="file")
    assert result.record_id == record.id
    assert record.account_external_id == ""
    assert record.fetched_at == NOW
    assert record.normalised_at is not None
    assert record.payload["filename"] == "october.sta"
    counts = result.counts
    assert counts["rows"] == 5
    assert counts["new"] == 5
    assert counts["duplicates"] == 0
    assert counts["too_old"] == 0
    assert counts["pending_skipped"] == 0
    assert counts["balances"] == 1
    assert counts["accounts_created"] == 1


def test_second_upload_finds_account() -> None:
    first = _first_import()

    second = import_statement(filename="november.sta", data=OVERLAP, now=NOW)

    assert second.connection_id == first.connection_id
    assert second.counts["rows"] == 4
    assert second.counts["new"] == 1
    assert second.counts["duplicates"] == 3
    assert second.counts["accounts_created"] == 0
    assert Account.objects.count() == 1
    assert Transaction.objects.count() == 6


def test_account_without_movements_gets_its_balance() -> None:
    _first_import()
    quiet = statement_account_id("mt940", "CH5604835012345678009")

    result = import_statement(filename="two.sta", data=ONE_QUIET, now=NOW)

    assert result.counts["rows"] == 1
    assert result.counts["new"] == 1
    assert result.counts["accounts_created"] == 1
    assert result.counts["balances"] == 2
    idle = Account.objects.get(external_id=quiet)
    assert idle.connection_id == result.connection_id
    assert not Transaction.objects.filter(account=idle).exists()
    assert list(
        BalanceSnapshot.objects.filter(account=idle).values_list("as_of", "amount", "currency")
    ) == [(date(2026, 11, 10), 25000, "CHF")]


def test_same_bytes_renamed_already_imported() -> None:
    first = _first_import()

    again = import_statement(filename="other.txt", data=STATEMENT, now=NOW)

    assert again.already_imported is True
    assert again.record_id == first.record_id is not None
    assert again.connection_id == first.connection_id
    assert again.normalised is False
    assert RawRecord.objects.filter(kind="file").count() == 1
    assert Transaction.objects.count() == 5


def test_same_bytes_under_a_new_institution_already_imported() -> None:
    first = _first_import("Home A")
    before = _stored()

    again = import_statement(
        filename="october.sta", data=STATEMENT, new_institution="Home B", now=NOW
    )

    assert (again.already_imported, again.record_id, again.connection_id) == (
        True,
        first.record_id,
        first.connection_id,
    )
    assert _stored() == before
    assert not Institution.objects.filter(name="Home B").exists()


def test_same_bytes_to_another_connection_already_imported() -> None:
    first = _first_import("Home A")
    other = import_statement(
        filename="b.sta",
        data=STATEMENT.replace(b"CH9300762011623852957", b"CH5604835012345678009"),
        new_institution="Home B",
        now=NOW,
    )
    before = _stored()

    again = import_statement(
        filename="october.sta", data=STATEMENT, connection_id=other.connection_id, now=NOW
    )

    assert (again.already_imported, again.record_id, again.connection_id) == (
        True,
        first.record_id,
        first.connection_id,
    )
    assert _stored() == before


def test_wrong_connection_refused() -> None:
    _first_import("Home A")
    other = import_statement(
        filename="b.sta",
        data=STATEMENT.replace(b"CH9300762011623852957", b"CH5604835012345678009"),
        new_institution="Home B",
        now=NOW,
    )
    before = _stored()

    with pytest.raises(StatementError) as exc:
        import_statement(
            filename="november.sta", data=OVERLAP, connection_id=other.connection_id, now=NOW
        )

    assert _conflict(exc) == "other_connection"
    assert _stored() == before


def test_connection_and_institution_together_refused() -> None:
    first = _first_import()
    before = _stored()
    with pytest.raises(StatementError) as exc:
        import_statement(
            filename="november.sta",
            data=OVERLAP,
            connection_id=first.connection_id,
            new_institution="Another",
            now=NOW,
        )
    assert _conflict(exc) == "two_homes"
    assert _stored() == before


def test_existing_institution_name_refused() -> None:
    Institution.objects.create(name="Taken", connector_type="file")
    before = _stored()
    with pytest.raises(StatementError) as exc:
        import_statement(filename="a.sta", data=STATEMENT, new_institution="Taken", now=NOW)
    assert _conflict(exc) == "name_taken"
    assert _stored() == before


def test_non_file_connection_refused() -> None:
    institution = Institution.objects.create(name="Synthetic Bank", connector_type="banksync")
    banksync = Connection.objects.create(institution=institution, status="active")
    before = _stored()

    with pytest.raises(StatementError) as exc:
        import_statement(filename="october.sta", data=STATEMENT, connection_id=banksync.id, now=NOW)

    assert _conflict(exc) == "not_file"
    assert _stored() == before


def test_unknown_connection_id_refused() -> None:
    with pytest.raises(StatementError) as exc:
        import_statement(filename="october.sta", data=STATEMENT, connection_id=999_999, now=NOW)
    assert _conflict(exc) == "no_connection"
    assert _stored() == (0, 0, 0, 0)


def test_empty_file_connection_chosen() -> None:
    institution = Institution.objects.create(name="Statements", connector_type="file")
    home = Connection.objects.create(institution=institution, status="active")

    result = import_statement(
        filename="october.sta", data=STATEMENT, connection_id=home.id, now=NOW
    )

    assert result.connection_id == home.id
    assert Account.objects.get().connection_id == home.id
    assert result.counts["new"] == 5


def test_refused_file_stores_nothing() -> None:
    with pytest.raises(StatementError) as exc:
        import_statement(filename="bad.sta", data=BAD_BALANCE, new_institution="acc-UBS", now=NOW)
    assert _code(exc) == "balance_mismatch"
    assert _stored() == (0, 0, 0, 0)


def test_alpian_currency_after_the_overview_stores_nothing() -> None:
    data = (FIXTURES.parent / "alpian_pdf" / "currency_after_subtotal.pdf").read_bytes()
    with pytest.raises(StatementError) as exc:
        import_statement(filename="alpian.pdf", data=data, new_institution="Alpian", now=NOW)
    assert _code(exc) == "bad_file"
    assert _stored() == (0, 0, 0, 0)
    assert BalanceSnapshot.objects.count() == 0


def test_alpian_currency_symbol_in_a_cell_stores_nothing() -> None:
    # "$50.00" in a CHF table must not be read as fifty francs.
    data = (FIXTURES.parent / "alpian_pdf" / "symbol_amount.pdf").read_bytes()
    with pytest.raises(StatementError) as exc:
        import_statement(filename="alpian.pdf", data=data, new_institution="Alpian", now=NOW)
    assert _code(exc) == "bad_file"
    assert _stored() == (0, 0, 0, 0)
    assert BalanceSnapshot.objects.count() == 0
    assert Transaction.objects.count() == 0


def test_unknown_format_refused() -> None:
    with pytest.raises(StatementError) as exc:
        import_statement(filename="x.csv", data=b"a,b\n1,2\n", new_institution="x", now=NOW)
    assert _code(exc) == "unknown_format"
    assert _stored() == (0, 0, 0, 0)


def test_too_large_refused() -> None:
    data = STATEMENT + b"\n" * (settings.IMPORT_MAX_BYTES + 1 - len(STATEMENT))
    assert len(data) == 5 * 1024 * 1024 + 1
    with pytest.raises(StatementError) as exc:
        import_statement(filename="big.sta", data=data, new_institution="acc-UBS", now=NOW)
    assert _code(exc) == "too_large"
    assert _stored() == (0, 0, 0, 0)


@pytest.fixture
def held_sync_lock() -> Iterator[psycopg.Connection]:
    db = settings.DATABASES["default"]
    conn = psycopg.connect(
        dbname=db["NAME"],
        user=db["USER"],
        password=db["PASSWORD"],
        host=db["HOST"],
        port=db["PORT"] or None,
        autocommit=True,
    )
    row = conn.execute("select pg_try_advisory_lock(hashtext('job:' || %s))", ("sync",)).fetchone()
    assert row == (True,)
    yield conn
    conn.close()


@pytest.mark.django_db(transaction=True)
def test_busy_lock_leaves_record(held_sync_lock: psycopg.Connection) -> None:
    result = _first_import()

    assert result.normalised is False
    record = RawRecord.objects.get(kind="file")
    assert result.record_id == record.id
    assert record.normalised_at is None
    assert not Transaction.objects.exists()
    assert result.counts["rows"] == 5
    assert result.counts["new"] == 0
    assert result.counts["duplicates"] == 0
    assert result.counts["balances"] == 0
    assert Account.objects.count() == 1  # accounts are upserted either way

    held_sync_lock.execute("select pg_advisory_unlock(hashtext('job:' || %s))", ("sync",))
    normalise(StageContext(), today=date(2026, 11, 15))

    record.refresh_from_db()
    assert record.normalised_at is not None
    assert Transaction.objects.count() == 5


def test_import_marks_connection_ok() -> None:
    result = _first_import()
    connection = Connection.objects.get(id=result.connection_id)
    assert connection.last_synced_at == NOW
    assert (connection.status, connection.last_error) == ("active", "")


def test_revoked_connection_refused() -> None:
    first = _first_import()
    Connection.objects.filter(id=first.connection_id).update(status="revoked")
    before = _stored()

    with pytest.raises(StatementError) as exc:
        import_statement(filename="november.sta", data=OVERLAP, now=NOW)

    assert _conflict(exc) == "revoked"
    assert _stored() == before
    assert Transaction.objects.count() == 5


def test_errored_connection_still_imports() -> None:
    # A rejected row marks a file connection `error`; that must not lock it out for good.
    first = _first_import()
    Connection.objects.filter(id=first.connection_id).update(status="error", last_error="x")

    result = import_statement(filename="november.sta", data=OVERLAP, now=NOW)

    assert result.connection_id == first.connection_id
    assert Connection.objects.get(id=first.connection_id).status == "active"


def _renaming_parse(name: str, monkeypatch: pytest.MonkeyPatch) -> None:
    real = type(MT940_IMPORTER).parse

    def parse(data: bytes) -> Statement:
        statement = real(MT940_IMPORTER, data)
        accounts = [dataclasses.replace(a, name=name) for a in statement.accounts]
        return dataclasses.replace(statement, accounts=accounts)

    monkeypatch.setattr(MT940_IMPORTER, "parse", parse)


def test_renamed_account_keeps_its_name(monkeypatch: pytest.MonkeyPatch) -> None:
    # Eddie renames the account in the admin: a later import leaves his name, even when
    # the importer's own name for it has changed meanwhile.
    _first_import("Home A")
    Account.objects.filter(external_id=ACCOUNT_ID).update(name="Household")
    import_statement(filename="november.sta", data=OVERLAP, now=NOW)
    assert Account.objects.get(external_id=ACCOUNT_ID).name == "Household"
    _renaming_parse("Current …2957", monkeypatch)
    import_statement(filename="december.sta", data=OVERLAP + b"\n", now=NOW)
    assert Account.objects.get(external_id=ACCOUNT_ID).name == "Household"


def test_importer_name_change_updates_unrenamed_account(monkeypatch: pytest.MonkeyPatch) -> None:
    # An account still carrying the importer's own name follows the importer's new name.
    _first_import()
    _renaming_parse("Current …2957", monkeypatch)
    import_statement(filename="november.sta", data=OVERLAP, now=NOW)
    assert Account.objects.get(external_id=ACCOUNT_ID).name == "Current …2957"


def test_log_line_has_no_contents(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.INFO, logger="ledger.services.imports"):
        result = _first_import()
    lines = [r.getMessage() for r in caplog.records if r.name == "ledger.services.imports"]
    assert len(lines) == 1
    line = lines[0]
    assert "mt940" in line
    assert f"connection {result.connection_id}" in line
    assert f"size {len(STATEMENT)}" in line
    assert "new=5" in line
    for secret in ("CH93", "2957", "october", "Bakery", "45.50", "4550", "acc-UBS"):
        assert secret not in line


def test_command_prints_counts(tmp_path: Path) -> None:
    path = tmp_path / "october.sta"
    path.write_bytes(STATEMENT)
    out = io.StringIO()

    call_command(
        "import_statement",
        str(path),
        "--institution",
        "x",
        "--now",
        "2026-11-15T12:00:00Z",
        stdout=out,
    )

    lines = out.getvalue().splitlines()
    assert "new=5" in lines
    assert "duplicates=0" in lines
    assert "format=mt940" in lines
    assert "normalised=True" in lines
    assert RawRecord.objects.get().fetched_at == NOW


def test_command_exits_1_on_refusal(tmp_path: Path) -> None:
    path = tmp_path / "october.sta"
    path.write_bytes(STATEMENT)
    err = io.StringIO()
    with pytest.raises(CommandError) as exc:
        call_command("import_statement", str(path), stderr=err)
    assert exc.value.returncode == 1
    assert "unknown_account" in str(exc.value)


def test_command_names_the_conflict_reason(tmp_path: Path) -> None:
    first = _first_import()
    Connection.objects.filter(id=first.connection_id).update(status="revoked")
    path = tmp_path / "november.sta"
    path.write_bytes(OVERLAP)
    with pytest.raises(CommandError) as exc:
        call_command("import_statement", str(path))
    assert str(exc.value) == "refused: account_conflict (revoked)"


def test_command_refuses_connection_and_institution_together(tmp_path: Path) -> None:
    path = tmp_path / "october.sta"
    path.write_bytes(STATEMENT)
    with pytest.raises(CommandError):
        call_command("import_statement", str(path), "--connection", "1", "--institution", "x")


OTHER_IBAN_STATEMENT = STATEMENT.replace(b"CH9300762011623852957", b"CH5604835012345678009")
TWO_ACCOUNTS = STATEMENT + OTHER_IBAN_STATEMENT


def test_new_account_joins_its_known_sibling() -> None:
    first = _first_import("Home A")

    result = import_statement(filename="both.sta", data=TWO_ACCOUNTS, now=NOW)

    assert result.connection_id == first.connection_id
    assert result.counts["accounts_created"] == 1
    assert result.counts["rows"] == 10
    assert (result.counts["new"], result.counts["duplicates"]) == (5, 5)
    assert set(Account.objects.values_list("connection_id", flat=True)) == {first.connection_id}


def test_accounts_known_on_two_connections_refused() -> None:
    _first_import("Home A")
    import_statement(filename="b.sta", data=OTHER_IBAN_STATEMENT, new_institution="Home B", now=NOW)
    before = _stored()

    with pytest.raises(StatementError) as exc:
        import_statement(filename="both.sta", data=TWO_ACCOUNTS, now=NOW)

    assert _conflict(exc) == "other_connection"
    assert _stored() == before


def test_rejected_rows_mark_the_connection_failed(monkeypatch: pytest.MonkeyPatch) -> None:
    real = type(MT940_IMPORTER).parse

    def parse(data: bytes) -> Statement:
        statement = real(MT940_IMPORTER, data)
        accounts = [
            dataclasses.replace(a, rejected=[Rejected(7, "bad_row")]) for a in statement.accounts
        ]
        return dataclasses.replace(statement, accounts=accounts)

    monkeypatch.setattr(MT940_IMPORTER, "parse", parse)

    result = _first_import()

    assert result.counts["rejected_bad_row"] == 1
    connection = Connection.objects.get(id=result.connection_id)
    assert (connection.status, connection.last_error) == ("error", "normalise:bad_row")
    assert connection.last_synced_at is None


def test_card_rows_the_importer_drops_show_in_the_counts() -> None:
    cards = FIXTURES.parent
    ubs = (cards / "ubs_card_csv" / "card.csv").read_bytes()
    ubs = ubs.replace(b"1234 5678 9012;5100 00XX XXXX 0001;Anna Muster;06.10", b"?;x;y;06.10")
    result = import_statement(filename="u.csv", data=ubs, new_institution="UBS card", now=NOW)
    assert (result.counts["rows"], result.counts["rejected_bad_row"]) == (4, 1)
    swiss = (cards / "swisscard_csv" / "card.csv").read_bytes()
    swiss = swiss.replace(b'"Cafe Due","3700 00**** *0002"', b'"Cafe Due",""')
    result = import_statement(filename="s.csv", data=swiss, new_institution="Swisscard", now=NOW)
    assert (result.counts["rows"], result.counts["pending_skipped"]) == (3, 1)


NOREF = (FIXTURES / "noref.mt940").read_bytes()
NOREF_OVERLAP = (FIXTURES / "noref_overlap.mt940").read_bytes()


def test_overlap_without_references_keys_by_occurrence() -> None:
    first = import_statement(filename="a.sta", data=NOREF, new_institution="Home", now=NOW)
    assert (first.counts["new"], first.counts["duplicates"]) == (4, 0)

    second = import_statement(filename="b.sta", data=NOREF_OVERLAP, now=NOW)

    assert (second.counts["rows"], second.counts["new"], second.counts["duplicates"]) == (5, 1, 4)
    assert Transaction.objects.count() == 5
    coffees = Transaction.objects.filter(booked_on=date(2026, 10, 3), amount=-420)
    assert coffees.count() == 2
    assert all(t.external_id is None for t in coffees)


def test_refusal_logged_with_code_format_and_size(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.INFO, logger="ledger.services.imports"):
        with pytest.raises(StatementError):
            import_statement(filename="october.sta", data=STATEMENT, now=NOW)
        with pytest.raises(StatementError):
            import_statement(filename="x.csv", data=b"a,b\n", now=NOW)
    lines = [r.getMessage() for r in caplog.records if r.name == "ledger.services.imports"]
    assert lines == [
        f"statement import refused: unknown_account format mt940 size {len(STATEMENT)}",
        "statement import refused: unknown_format format unknown size 4",
    ]
    assert all(r.levelno == logging.INFO for r in caplog.records)


def test_conflict_refusal_logs_its_reason(caplog: pytest.LogCaptureFixture) -> None:
    Institution.objects.create(name="Taken", connector_type="file")
    with (
        caplog.at_level(logging.INFO, logger="ledger.services.imports"),
        pytest.raises(StatementError),
    ):
        import_statement(filename="a.sta", data=STATEMENT, new_institution="Taken", now=NOW)
    lines = [r.getMessage() for r in caplog.records if r.name == "ledger.services.imports"]
    assert lines == [
        f"statement import refused: account_conflict (name_taken) format mt940 size "
        f"{len(STATEMENT)}"
    ]


def test_normalise_bug_leaves_record_for_the_sync(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def broken(record: RawRecord, counts: object) -> None:
        raise NormaliseError(f"raw record {record.id} has a file that no longer parses")

    monkeypatch.setattr(normalise_module, "_file_units", broken)

    with caplog.at_level(logging.WARNING, logger="ledger.services.imports"):
        result = _first_import()

    assert result.normalised is False
    record = RawRecord.objects.get(kind="file")
    assert result.record_id == record.id
    assert record.normalised_at is None
    assert not Transaction.objects.exists()
    assert Connection.objects.get(id=result.connection_id).last_synced_at is None
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert warnings == [f"statement import: record {record.id} failed to normalise"]


def test_institution_name_longer_than_the_field_is_refused() -> None:
    too_long = "x" * (Institution._meta.get_field("name").max_length + 1)  # type: ignore[operator]
    before = _stored()
    with pytest.raises(StatementError) as exc:
        import_statement(filename="october.sta", data=STATEMENT, new_institution=too_long, now=NOW)
    assert _conflict(exc) == "name_too_long"
    assert _stored() == before


def test_normalise_failure_is_flagged_failed(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(record: RawRecord, counts: object) -> None:
        raise NormaliseError("no")

    monkeypatch.setattr(normalise_module, "_file_units", broken)
    result = _first_import()
    assert result.failed is True
    assert result.normalised is False


def test_clean_import_is_not_flagged_failed() -> None:
    assert _first_import().failed is False


# A bank reference unique in one file can repeat in a longer export of the same account,
# where the bank reused it for an earlier booking. Each booking must stay one row.
REUSED_MONTHLY = (FIXTURES / "reused_monthly.mt940").read_bytes()
REUSED_EXPORT = (FIXTURES / "reused_export.mt940").read_bytes()
SALARY = ("2610021002", "C", 250000, "REF0001", "Example Employer Ltd")
BAKERY = ("2610051005", "D", 4550, "REF0003", "Corner Bakery Sampleton")
BOOKSHOP = ("2609200920", "D", 1200, "REF0003", "Village Bookshop Sampleton")
PHARMACY = ("2610201020", "D", 3000, "REF0007", "Riverside Pharmacy Sampleton")
FLORIST = ("2611021102", "D", 2500, "REF0003", "Meadow Florist Sampleton")


def _mt940(*entries: tuple[str, str, int, str, str]) -> bytes:
    """One synthetic statement for account CH4431999123000889012 holding `entries`."""
    opening = 100000
    lines = [":20:STMTX", ":25:CH4431999123000889012", ":28C:1/1", ":60F:C260901CHF1000,00"]
    for dates, mark, cents, reference, text in entries:
        opening += cents if mark == "C" else -cents
        lines += [f":61:{dates}{mark}{cents // 100},{cents % 100:02d}NMSC//{reference}", "X"]
        lines.append(f":86:{text}")
    lines.append(f":62F:C261130CHF{opening // 100},{opening % 100:02d}")
    return ("\n".join(lines) + "\n").encode()


def _bookings() -> list[tuple[date, int, str | None]]:
    rows = Transaction.objects.order_by("booked_on", "amount")
    return [(t.booked_on, t.amount, t.external_id) for t in rows]


def test_monthly_then_longer_export_with_the_reference_twice_books_it_once() -> None:
    first = import_statement(filename="m.sta", data=REUSED_MONTHLY, new_institution="H", now=NOW)
    assert (first.counts["new"], first.counts["duplicates"]) == (2, 0)

    second = import_statement(filename="e.sta", data=REUSED_EXPORT, now=NOW)

    assert (second.counts["rows"], second.counts["new"], second.counts["duplicates"]) == (4, 2, 2)
    assert _bookings() == [
        (date(2026, 9, 20), -1200, None),  # the reused reference keys by occurrence
        (date(2026, 10, 2), 250000, "REF0001"),
        (date(2026, 10, 5), -4550, "REF0003"),  # still the row stored by the monthly file
        (date(2026, 10, 20), -3000, "REF0007"),
    ]


@pytest.mark.parametrize(
    "export",
    [
        _mt940(BOOKSHOP, SALARY, BAKERY, PHARMACY),  # the reused one first
        _mt940(SALARY, BAKERY, PHARMACY, BOOKSHOP),  # the stored one first
    ],
)
def test_the_stored_row_keeps_its_reference_wherever_the_reuse_sits(export: bytes) -> None:
    import_statement(filename="m.sta", data=_mt940(SALARY, BAKERY), new_institution="H", now=NOW)
    import_statement(filename="e.sta", data=export, now=NOW)

    assert Transaction.objects.count() == 4
    keyed = Transaction.objects.get(external_id="REF0003")
    assert (keyed.booked_on, keyed.amount) == (date(2026, 10, 5), -4550)


def test_longer_export_then_monthly_books_the_shared_row_once() -> None:
    import_statement(filename="e.sta", data=REUSED_EXPORT, new_institution="H", now=NOW)

    monthly = import_statement(filename="m.sta", data=REUSED_MONTHLY, now=NOW)

    assert (monthly.counts["new"], monthly.counts["duplicates"]) == (0, 2)
    assert _bookings() == [
        (date(2026, 9, 20), -1200, None),
        (date(2026, 10, 2), 250000, "REF0001"),
        (date(2026, 10, 5), -4550, None),  # stays on the key the export gave it
        (date(2026, 10, 20), -3000, "REF0007"),
    ]


def test_reference_repeated_in_both_files() -> None:
    import_statement(filename="a.sta", data=_mt940(BOOKSHOP, BAKERY), new_institution="H", now=NOW)

    later = import_statement(filename="b.sta", data=_mt940(BAKERY, FLORIST), now=NOW)

    assert (later.counts["new"], later.counts["duplicates"]) == (1, 1)
    assert [(b, a) for b, a, _ in _bookings()] == [
        (date(2026, 9, 20), -1200),
        (date(2026, 10, 5), -4550),
        (date(2026, 11, 2), -2500),
    ]


def test_a_corrected_booking_under_its_reference_is_updated_in_place() -> None:
    import_statement(filename="a.sta", data=_mt940(BAKERY), new_institution="H", now=NOW)
    corrected = ("2610061006", "D", 4500, "REF0003", "Corner Bakery Sampleton")

    later = import_statement(filename="b.sta", data=_mt940(corrected), now=NOW)

    assert (later.counts["new"], later.counts["duplicates"]) == (0, 1)
    assert _bookings() == [(date(2026, 10, 6), -4500, "REF0003")]


def test_more_imports_and_a_renormalise_keep_the_same_bookings() -> None:
    files = [REUSED_MONTHLY, REUSED_EXPORT, REUSED_MONTHLY + b"\n", REUSED_EXPORT + b"\n"]
    import_statement(filename="0.sta", data=files[0], new_institution="H", now=NOW)
    for n, data in enumerate(files[1:], start=1):
        import_statement(filename=f"{n}.sta", data=data, now=NOW)
    assert Transaction.objects.count() == 4
    before = list(Transaction.objects.order_by("id").values_list("id", "dedupe_hash", "amount"))

    normalise(StageContext(since=date(2026, 9, 1)), today=NOW.date())

    assert list(Transaction.objects.order_by("id").values_list("id", "dedupe_hash", "amount")) == (
        before
    )


def test_overlapping_statements_in_one_file_book_each_booking_once() -> None:
    data = (FIXTURES / "overlap_in_one.mt940").read_bytes()

    result = import_statement(filename="o.sta", data=data, new_institution="H", now=NOW)

    assert (result.counts["rows"], result.counts["new"]) == (4, 4), result.counts
    assert _bookings() == [
        (date(2026, 10, 2), 250000, "REF0101"),
        (date(2026, 10, 5), -4550, None),
        (date(2026, 10, 10), -30000, "REF0103"),
        (date(2026, 10, 12), -1800, None),  # a different booking that reuses REF0102
    ]
    normalise(StageContext(since=date(2026, 10, 1)), today=NOW.date())
    assert Transaction.objects.count() == 4


# A row stored by its reference, then a later export repeating that reference for another
# booking, then a parser fix. A re-normalise from a date after the first file must still
# leave one row for it.
REUSED_FIRST = (FIXTURES / "reused_first.mt940").read_bytes()
REUSED_LATER = (FIXTURES / "reused_later.mt940").read_bytes()
AFTER_FIRST = date(2026, 10, 1)  # the first file's window ends on 09-30


def _parser_fix(monkeypatch: pytest.MonkeyPatch, text: str, **changes: Any) -> None:
    """From now on, MT940 rows whose description holds `text` parse with `changes`."""
    real = Mt940Importer.parse

    def parse(self: Mt940Importer, data: bytes) -> Statement:
        statement = real(self, data)
        accounts = [
            dataclasses.replace(
                account,
                rows=[
                    dataclasses.replace(row, **changes) if text in row.description else row
                    for row in account.rows
                ],
            )
            for account in statement.accounts
        ]
        return dataclasses.replace(statement, accounts=accounts)

    monkeypatch.setattr(Mt940Importer, "parse", parse)


@pytest.mark.parametrize(
    "changes",
    [{"amount": -4505}, {"booked_on": date(2026, 9, 6)}],
    ids=["amount", "date"],
)
def test_a_since_renormalise_after_a_parser_fix_keeps_one_row(
    monkeypatch: pytest.MonkeyPatch, changes: dict[str, Any]
) -> None:
    import_statement(filename="f.sta", data=REUSED_FIRST, new_institution="H", now=NOW)
    import_statement(filename="l.sta", data=REUSED_LATER, now=NOW)
    assert _bookings() == [
        (date(2026, 9, 5), -4550, "REF0003"),
        (date(2026, 10, 8), -1200, None),
        (date(2026, 11, 3), -3000, "REF0007"),
    ]
    _parser_fix(monkeypatch, "Bakery", **changes)

    counts = normalise(StageContext(since=AFTER_FIRST), today=NOW.date()).counts

    bakery = {"booked_on": date(2026, 9, 5), "amount": -4550, **changes}
    assert _bookings() == [
        (bakery["booked_on"], bakery["amount"], "REF0003"),
        (date(2026, 10, 8), -1200, None),
        (date(2026, 11, 3), -3000, "REF0007"),
    ]
    assert counts["records"] == 2  # the later export, and the first file it shares REF0003 with


def test_a_since_renormalise_leaves_files_sharing_no_reference_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    unrelated = REUSED_FIRST.replace(b"REF0003", b"REF0009").replace(b"Bakery", b"Deli")
    import_statement(filename="u.sta", data=unrelated, new_institution="H", now=NOW)
    import_statement(filename="f.sta", data=REUSED_FIRST, now=NOW)
    import_statement(filename="l.sta", data=REUSED_LATER, now=NOW)
    before = list(Transaction.objects.order_by("id").values_list("id", "dedupe_hash", "amount"))

    counts = normalise(StageContext(since=AFTER_FIRST), today=NOW.date()).counts

    assert counts["records"] == 2
    after = list(Transaction.objects.order_by("id").values_list("id", "dedupe_hash", "amount"))
    assert after == before


def _september(*entries: tuple[str, str, int, str, str]) -> bytes:
    """A statement for the reused fixtures' account whose window ends on 09-30."""
    balance = 100000
    lines = [":20:STMTS", ":25:CH4431999123000889012", ":28C:9/1", ":60F:C260901CHF1000,00"]
    for dates, mark, cents, reference, text in entries:
        balance += cents if mark == "C" else -cents
        lines += [f":61:{dates}{mark}{cents // 100},{cents % 100:02d}NMSC//{reference}", "X"]
        lines.append(f":86:{text}")
    lines.append(f":62F:C260930CHF{balance // 100},{balance % 100:02d}")
    return ("\n".join(lines) + "\n").encode()


def test_a_since_renormalise_follows_shared_references_through_older_files(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The later export reaches the middle file by REF0003, and only through it the oldest
    # file, which holds the tea as the one row with REF0011.
    bakery = ("2609050905", "D", 4550, "REF0003", "Corner Bakery Sampleton")
    tea = ("2609100910", "D", 650, "REF0011", "Hilltop Tea Room Sampleton")
    cake = ("2609120912", "D", 900, "REF0011", "Hilltop Cake Stall Sampleton")
    import_statement(filename="o.sta", data=_september(tea), new_institution="H", now=NOW)
    import_statement(filename="m.sta", data=_september(bakery, tea, cake), now=NOW)
    import_statement(filename="l.sta", data=REUSED_LATER, now=NOW)
    assert Transaction.objects.count() == 5
    _parser_fix(monkeypatch, "Tea Room", amount=-605)

    counts = normalise(StageContext(since=AFTER_FIRST), today=NOW.date()).counts

    assert counts["records"] == 3
    assert list(
        Transaction.objects.filter(description__contains="Tea").values_list("amount", "external_id")
    ) == [(-605, "REF0011")]
    assert Transaction.objects.count() == 5


def _other_session() -> psycopg.Connection:
    db = settings.DATABASES["default"]
    return psycopg.connect(
        dbname=db["NAME"],
        user=db["USER"],
        password=db["PASSWORD"],
        host=db["HOST"],
        port=db["PORT"] or None,
        autocommit=True,
    )


# Sessions on this test database stuck waiting for a lock.
_WAITING = """
    select count(*) from pg_locks l join pg_stat_activity a using (pid)
    where not l.granted and a.datname = current_database()
"""


def _race(monkeypatch: pytest.MonkeyPatch, **targets: dict[str, Any]) -> dict[str, Any]:
    """Upload STATEMENT once per target, the second starting while the first is mid-store.

    The first upload stops just before storing its record and waits until the second is
    blocked on a database lock (or 3 seconds, if it never blocks), so the second's checks
    run while the first's rows are written but not committed.
    """
    (first, second) = targets
    real_store = imports_module._store
    storing = threading.Event()
    watcher = _other_session()

    def store(*args: Any, **kwargs: Any) -> RawRecord:
        if threading.current_thread().name == first:
            storing.set()
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline:
                row = watcher.execute(_WAITING).fetchone()
                if row and row[0]:
                    break
                time.sleep(0.02)
        return real_store(*args, **kwargs)

    monkeypatch.setattr(imports_module, "_store", store)
    outcomes: dict[str, Any] = {}

    def upload() -> None:
        name = threading.current_thread().name
        try:
            outcomes[name] = import_statement(
                filename="october.sta", data=STATEMENT, now=NOW, **targets[name]
            )
        except Exception as exc:
            outcomes[name] = exc
        finally:
            db_connection.close()

    threads = {name: threading.Thread(target=upload, name=name) for name in targets}
    threads[first].start()
    assert storing.wait(10), outcomes
    threads[second].start()
    for thread in threads.values():
        thread.join(30)
    watcher.close()
    return outcomes


def _file_connection(name: str) -> Connection:
    institution = Institution.objects.create(name=name, connector_type="file")
    return Connection.objects.create(institution=institution, status="active")


@pytest.mark.django_db(transaction=True)
def test_parallel_uploads_to_two_connections_store_the_file_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home_a, home_b = _file_connection("Home A"), _file_connection("Home B")

    outcomes = _race(monkeypatch, a={"connection_id": home_a.id}, b={"connection_id": home_b.id})

    winner, loser = outcomes["a"], outcomes["b"]
    assert isinstance(winner, ImportResult) and isinstance(loser, ImportResult), outcomes
    record = RawRecord.objects.get(kind="file")
    assert (winner.already_imported, winner.record_id) == (False, record.id)
    assert (loser.already_imported, loser.record_id, loser.connection_id) == (
        True,
        record.id,
        home_a.id,
    )
    assert list(Account.objects.values_list("connection_id", flat=True)) == [home_a.id]
    assert Transaction.objects.count() == 5


@pytest.mark.django_db(transaction=True)
def test_parallel_uploads_under_one_new_name_report_already_imported(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    outcomes = _race(monkeypatch, a={"new_institution": "Home"}, b={"new_institution": "Home"})

    winner, loser = outcomes["a"], outcomes["b"]
    assert isinstance(winner, ImportResult) and isinstance(loser, ImportResult), outcomes
    record = RawRecord.objects.get(kind="file")
    assert (loser.already_imported, loser.record_id, loser.connection_id) == (
        True,
        record.id,
        winner.connection_id,
    )
    assert Institution.objects.filter(name="Home").count() == 1
    assert Account.objects.count() == 1
    assert Transaction.objects.count() == 5


def test_rejections_of_a_card_account_with_no_kept_rows_mark_the_connection_failed() -> None:
    # The second account's only row is rejected, so the account isn't imported. Its
    # rejection still has to count, or the import reports a clean file and marks it ok.
    cards = FIXTURES.parent
    lines = (cards / "ubs_card_csv" / "card.csv").read_bytes().decode("latin-1").split("\n")
    other = lines[2].replace("1234 5678 9012", "9999 8888 7777").replace(";20.00;;", ";;;")
    ubs = "\n".join([*lines[:2], other, *lines[2:]]).encode("latin-1")
    swiss = (cards / "swisscard_csv" / "card.csv").read_bytes()
    lines = swiss.decode().splitlines(keepends=True)
    other = lines[2].replace("*0002", "*0003").replace('"12.40"', '"-12.40"')
    swiss = "".join([lines[0], other, *lines[1:]]).encode()
    for name, data, reason in (("u.csv", ubs, "bad_row"), ("s.csv", swiss, "amount_mismatch")):
        result = import_statement(filename=name, data=data, new_institution=name, now=NOW)
        assert result.counts[f"rejected_{reason}"] == 1, result.counts
        connection = Connection.objects.get(id=result.connection_id)
        assert (connection.status, connection.last_error) == ("error", f"normalise:{reason}")
        assert connection.last_synced_at is None


def test_a_renormalise_from_a_quiet_statements_closing_date_picks_the_file_up() -> None:
    # The file's last statement has a closing balance but no movements.
    data = STATEMENT + (FIXTURES / "empty.mt940").read_bytes()
    import_statement(filename="a.sta", data=data, new_institution="H", now=NOW)

    result = normalise(StageContext(since=date(2026, 11, 30)), today=NOW.date())

    assert result.counts["records"] == 1
