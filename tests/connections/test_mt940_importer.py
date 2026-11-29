from datetime import date
from pathlib import Path

import pytest

from connections.connectors import files
from connections.connectors.files import importer_for, importer_named
from connections.connectors.files.mt940 import MT940_IMPORTER
from connections.domain.statements import (
    StatementBalance,
    StatementError,
    statement_account_id,
)

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "mt940"
IBAN = "CH9300762011623852957"


def fixture(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


def refusal(data: bytes) -> str:
    with pytest.raises(StatementError) as caught:
        MT940_IMPORTER.parse(data)
    return caught.value.code


def test_detects_mt940() -> None:
    assert importer_for("x.sta", fixture("statement.mt940")) is MT940_IMPORTER
    assert importer_for("x.txt", b"\r\n  {1:F01EXAMPLEXXXX0000000000}{4:\n:20:A\n") is (
        MT940_IMPORTER
    )
    with pytest.raises(StatementError) as caught:
        importer_for("x.csv", b"a,b\n")
    assert caught.value.code == "unknown_format"


def test_two_matching_importers_are_ambiguous(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(files, "IMPORTERS", (MT940_IMPORTER, MT940_IMPORTER))
    with pytest.raises(StatementError) as caught:
        importer_for("x.sta", fixture("statement.mt940"))
    assert caught.value.code == "ambiguous_format"


def test_importer_named() -> None:
    assert MT940_IMPORTER.format == "mt940"
    assert importer_named("mt940") is MT940_IMPORTER
    with pytest.raises(KeyError):
        importer_named("nope")


def test_parses_statement() -> None:
    statement = MT940_IMPORTER.parse(fixture("statement.mt940"))
    assert statement.format == "mt940"
    [account] = statement.accounts
    assert account.external_id == statement_account_id("mt940", IBAN)
    assert account.name == "Account …2957"
    assert account.type == "current"
    assert account.currency == "CHF"
    assert [r.amount for r in account.rows] == [250000, -4550, -30000, -500, 35]
    assert {r.currency for r in account.rows} == {"CHF"}
    assert [r.external_id for r in account.rows] == [f"REF000{n}" for n in range(1, 6)]
    assert [r.flow_hint for r in account.rows] == ["transfer", "", "transfer", "fee", "interest"]
    assert account.rows[0].description == "SALARY OCTOBER Example Employer Ltd"
    assert account.rows[0].merchant_raw == account.rows[0].description
    assert account.closing == StatementBalance(date(2026, 10, 31), 314985, "CHF")
    assert (account.since, account.until) == (date(2026, 10, 2), date(2026, 10, 31))
    assert account.rejected == []


def test_booked_on_is_entry_date_value_on_is_value_date() -> None:
    [account] = MT940_IMPORTER.parse(fixture("new_year.mt940")).accounts
    [row] = account.rows
    assert row.booked_on == date(2027, 1, 2)
    assert row.value_on == date(2026, 12, 31)
    assert row.amount == 1000


def test_overlap_parses_to_the_same_keys() -> None:
    [first] = MT940_IMPORTER.parse(fixture("statement.mt940")).accounts
    [second] = MT940_IMPORTER.parse(fixture("overlap.mt940")).accounts
    assert second.external_id == first.external_id
    assert second.rows[:3] == first.rows[2:]
    assert second.closing == StatementBalance(date(2026, 11, 3), 313785, "CHF")


def test_balance_mismatch_refused() -> None:
    assert refusal(fixture("bad_balance.mt940")) == "balance_mismatch"


def test_no_entries_refused() -> None:
    assert refusal(fixture("empty.mt940")) == "no_accounts"


def test_reversal_signs() -> None:
    data = (
        b":20:REV\n:25:CH9300762011623852957\n:28C:1/1\n:60F:C261001CHF100,00\n"
        b":61:2610021002RC10,00NMSC//REF0101\nREVERSED CREDIT\n"
        b":61:2610031003RD5,00NMSC//REF0102\nREVERSED DEBIT\n"
        b":62F:C261003CHF95,00\n"
    )
    [account] = MT940_IMPORTER.parse(data).accounts
    assert [r.amount for r in account.rows] == [-1000, 500]


def test_statements_for_one_account_merge() -> None:
    data = fixture("statement.mt940") + fixture("overlap.mt940").replace(
        b"REF0003", b"REF0013"
    ).replace(b"REF0004", b"REF0014").replace(b"REF0005", b"REF0015")
    [account] = MT940_IMPORTER.parse(data).accounts
    assert len(account.rows) == 9
    assert account.closing == StatementBalance(date(2026, 11, 3), 313785, "CHF")
    assert (account.since, account.until) == (date(2026, 10, 2), date(2026, 11, 3))


def test_each_statement_is_checked() -> None:
    # The second statement is off by a centime; the first is fine.
    data = fixture("statement.mt940") + fixture("overlap.mt940").replace(b"3137,85", b"3137,86")
    assert refusal(data) == "balance_mismatch"


def test_missing_type_code_keeps_every_entry() -> None:
    # The library's own transaction list lets the next :61: overwrite an entry that
    # has no type code. The importer must still see all five.
    data = fixture("statement.mt940").replace(b"NMSC0002//REF0002", b"//REF0002")
    [account] = MT940_IMPORTER.parse(data).accounts
    assert [r.external_id for r in account.rows] == [f"REF000{n}" for n in range(1, 6)]
    assert account.rows[1].description == "CARD PAYMENT Corner Bakery Sampleton"
    assert account.rows[1].flow_hint == ""


def test_digits_run_into_the_amount_are_refused() -> None:
    # With no type code, a numeric customer reference reads as more decimals: 45,500002.
    data = fixture("statement.mt940").replace(b"NMSC0002//REF0002", b"0002//REF0002")
    assert refusal(data) == "bad_file"


@pytest.mark.parametrize(
    "data",
    [
        b":20:X\n:25:CH9300762011623852957\n:60F:C261001CHF1000,00\n:61:garbage\n",
        b":20:X\n:25:CH9300762011623852957\n:60F:C261001CHF1000,001\n"
        b":61:2610021002C1,00NMSC//R\n:62F:C261001CHF1001,001\n",
        b":20:X\n:25:CH9300762011623852957\n:60F:C261001ZZZ1000,00\n"
        b":61:2610021002C1,00NMSC//R\n:62F:C261001ZZZ1001,00\n",
        b":20:X\n:25:CH9300762011623852957\n:61:2610021002C1,00NMSC//R\n:62F:C261001CHF1,00\n",
        b":20:X\n:25:CH9300762011623852957\n:60F:C261001CHF0,00\n:61:2610021002C1,00NMSC//R\n",
    ],
    ids=["bad_entry", "extra_decimals", "bad_currency", "no_opening", "no_closing"],
)
def test_malformed_files_are_bad_file(data: bytes) -> None:
    assert refusal(data) == "bad_file"


def test_refusal_carries_no_file_content() -> None:
    with pytest.raises(StatementError) as caught:
        MT940_IMPORTER.parse(b":20:X\n:25:CH9300762011623852957\n:61:SECRET PAYEE\n")
    assert str(caught.value) == "bad_file"
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None or caught.value.__suppress_context__


def test_swift_envelope_bom_and_crlf_parse_the_same() -> None:
    plain = fixture("statement.mt940")
    wrapped = (
        b"\xef\xbb\xbf{1:F01EXAMPLEXXXX0000000000}{2:O940}{4:\r\n"
        + plain.replace(b"\n", b"\r\n")
        + b"-}\r\n"
    )
    assert importer_for("x.sta", wrapped) is MT940_IMPORTER
    assert MT940_IMPORTER.parse(wrapped) == MT940_IMPORTER.parse(plain)


def test_nonref_rows_have_no_external_id() -> None:
    # Normalise dedupes by external_id, so a placeholder reference would merge two rows.
    data = (
        fixture("statement.mt940")
        .replace(b"//REF0002", b"//NONREF")
        .replace(b"//REF0004", b"//nonref")
    )
    [account] = MT940_IMPORTER.parse(data).accounts
    assert [r.external_id for r in account.rows] == ["REF0001", None, "REF0003", None, "REF0005"]


def test_shared_references_have_no_external_id() -> None:
    data = fixture("statement.mt940").replace(b"//REF0004", b"//REF0002")
    [account] = MT940_IMPORTER.parse(data).accounts
    assert [r.external_id for r in account.rows] == ["REF0001", None, "REF0003", None, "REF0005"]


def test_references_must_be_unique_across_the_files_statements() -> None:
    # Two statements for one account: a reference repeated across them is not unique.
    data = fixture("statement.mt940") + fixture("overlap.mt940")
    [account] = MT940_IMPORTER.parse(data).accounts
    assert [r.external_id for r in account.rows] == (
        ["REF0001", "REF0002"] + [None] * 6 + ["REF0006"]
    )
