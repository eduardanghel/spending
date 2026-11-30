from datetime import date
from pathlib import Path
from typing import Any

import pytest
from mt940.models import Amount, Balance, Date

from connections.connectors import files
from connections.connectors.files import importer_for, importer_named
from connections.connectors.files.mt940 import (
    MT940_IMPORTER,
    _Bad,
    _Builder,
    parse_keeping_copies,
)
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


def test_account_without_entries_keeps_its_balance() -> None:
    [account] = MT940_IMPORTER.parse(fixture("empty.mt940")).accounts
    assert account.external_id == statement_account_id("mt940", IBAN)
    assert account.rows == []
    assert account.closing == StatementBalance(date(2026, 11, 30), 100000, "CHF")
    # With no rows, the window is the statement's own period.
    assert (account.since, account.until) == (date(2026, 11, 1), date(2026, 11, 30))


def test_two_accounts_one_without_entries() -> None:
    quiet = "CH5604835012345678009"
    busy, idle = MT940_IMPORTER.parse(fixture("two_accounts.mt940")).accounts
    assert busy.external_id == statement_account_id("mt940", IBAN)
    assert [(r.external_id, r.amount) for r in busy.rows] == [("REF0008", -2000)]
    assert busy.closing == StatementBalance(date(2026, 11, 10), 311785, "CHF")
    assert (busy.since, busy.until) == (date(2026, 11, 10), date(2026, 11, 10))
    assert idle.external_id == statement_account_id("mt940", quiet)
    assert idle.name == "Account …8009"
    assert idle.rows == []
    assert idle.closing == StatementBalance(date(2026, 11, 10), 25000, "CHF")
    assert (idle.since, idle.until) == (date(2026, 11, 1), date(2026, 11, 10))


def test_quiet_statements_merge_to_the_widest_period() -> None:
    later = fixture("empty.mt940").replace(b"261101", b"261201").replace(b"261130", b"261231")
    [account] = MT940_IMPORTER.parse(later + fixture("empty.mt940")).accounts
    assert account.closing == StatementBalance(date(2026, 12, 31), 100000, "CHF")
    assert (account.since, account.until) == (date(2026, 11, 1), date(2026, 12, 31))


def test_header_only_file_has_no_accounts() -> None:
    assert refusal(b":20:STMT2611\n:25:CH9300762011623852957\n:28C:1/1\n") == "no_accounts"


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


def test_a_last_statement_without_movements_ends_the_window_at_its_closing() -> None:
    # A re-normalise picks records by the window's end, so it must reach the newest
    # closing balance even when that statement booked nothing.
    data = fixture("statement.mt940") + fixture("empty.mt940")
    [account] = MT940_IMPORTER.parse(data).accounts
    assert len(account.rows) == 5
    assert account.closing == StatementBalance(date(2026, 11, 30), 100000, "CHF")
    assert (account.since, account.until) == (date(2026, 10, 2), date(2026, 11, 30))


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


_OPEN = Balance("C", Amount("1000,00", "C", "CHF"), Date(2026, 10, 1))
_ENTRY = {"date": date(2026, 10, 2), "amount": Amount("1,00", "C", "CHF"), "status": "C"}


@pytest.mark.parametrize(
    "events",
    [
        [("account", "A"), ("entry", _ENTRY)],
        [("account", "A"), ("opening", _OPEN), ("entry", _ENTRY), ("account", "B")],
        [("account", "A"), ("opening", _OPEN), ("entry", _ENTRY), ("opening", _OPEN)],
        [("account", "A"), ("closing", _OPEN)],
        [("opening", _OPEN)],
        [("account", "A"), ("opening", _OPEN), ("entry", _ENTRY)],
    ],
    ids=["entry_first", "account_inside", "opening_twice", "closing_first", "no_account", "open"],
)
def test_tags_out_of_order_are_the_bad_file_error(events: list[tuple[str, Any]]) -> None:
    # Called directly: parse() would turn any exception, an AssertionError too, into
    # bad_file, and asserts vanish under `python -O`.
    builder = _Builder()
    builder.events = events
    with pytest.raises(_Bad):
        builder.build()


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
    assert [r.reference for r in account.rows] == ["REF0001", "", "REF0003", "", "REF0005"]


def test_shared_references_have_no_external_id_but_keep_their_reference() -> None:
    data = fixture("statement.mt940").replace(b"//REF0004", b"//REF0002")
    [account] = MT940_IMPORTER.parse(data).accounts
    assert [r.external_id for r in account.rows] == ["REF0001", None, "REF0003", None, "REF0005"]
    assert [r.reference for r in account.rows] == [f"REF000{n}" for n in (1, 2, 3, 2, 5)]


def test_a_row_repeated_identically_across_the_files_statements_is_one_row() -> None:
    # Two overlapping statements for one account: the entries they share are one booking.
    data = fixture("statement.mt940") + fixture("overlap.mt940")
    [account] = MT940_IMPORTER.parse(data).accounts
    assert [r.external_id for r in account.rows] == [f"REF000{n}" for n in range(1, 7)]
    assert sum(r.amount for r in account.rows) == 213785


def test_overlapping_statements_keep_a_different_row_that_reuses_a_reference() -> None:
    [account] = MT940_IMPORTER.parse(fixture("overlap_in_one.mt940")).accounts
    assert [(r.booked_on.day, r.amount, r.external_id, r.reference) for r in account.rows] == [
        (2, 250000, "REF0101", "REF0101"),
        (5, -4550, None, "REF0102"),
        (10, -30000, "REF0103", "REF0103"),
        (12, -1800, None, "REF0102"),  # another booking under the bakery's reference
    ]
    assert account.closing == StatementBalance(date(2026, 10, 12), 313650, "CHF")


def test_parse_keeping_copies_reads_overlaps_as_before_210() -> None:
    # The cleanup command needs the rows a file gave before overlaps were dropped: every
    # copy, a reference keying a row only when no other row of the account shares it.
    data = fixture("overlap_in_one.mt940")
    [account] = parse_keeping_copies(data).accounts
    assert [(r.booked_on.day, r.amount, r.external_id, r.reference) for r in account.rows] == [
        (2, 250000, "REF0101", "REF0101"),
        (5, -4550, None, "REF0102"),
        (10, -30000, None, "REF0103"),
        (5, -4550, None, "REF0102"),
        (10, -30000, None, "REF0103"),
        (12, -1800, None, "REF0102"),
    ]
    current = MT940_IMPORTER.parse(data).accounts[0]
    assert account.closing == current.closing
    assert (account.since, account.until) == (current.since, current.until)


def test_parse_keeping_copies_refuses_what_parse_refuses() -> None:
    with pytest.raises(StatementError) as caught:
        parse_keeping_copies(fixture("bad_balance.mt940"))
    assert caught.value.code == "balance_mismatch"
    with pytest.raises(StatementError) as caught:
        parse_keeping_copies(fixture("statement.mt940").split(b":62F:")[0])  # never closes
    assert caught.value.code == "bad_file"


def test_identical_rows_within_one_statement_stay_apart() -> None:
    # Only a repeat across statements is an overlap; inside one it is a second booking.
    entry = b":61:2610051005D45,50NMSC0002//REF0002\nCARD PAYMENT\n:86:Corner Bakery Sampleton\n"
    data = (
        fixture("statement.mt940")
        .replace(entry, entry * 2)
        .replace(b"C261031CHF3149,85", b"C261031CHF3104,35")
    )
    [account] = MT940_IMPORTER.parse(data).accounts
    assert [r.reference for r in account.rows].count("REF0002") == 2


def test_a_repeat_across_statements_matches_one_copy_each() -> None:
    # Twice in each statement is the same two bookings, not four.
    entry = b":61:2610101010D300,00NTRF0003//REF0003\nSTANDING ORDER\n:86:Savings top-up\n"
    first = fixture("statement.mt940").replace(entry, entry * 2)
    first = first.replace(b"C261031CHF3149,85", b"C261031CHF2849,85")
    second = fixture("overlap.mt940").replace(entry, entry * 2)
    second = second.replace(b"C261103CHF3137,85", b"C261103CHF2837,85")
    [account] = MT940_IMPORTER.parse(first + second).accounts
    assert [r.reference for r in account.rows].count("REF0003") == 2


@pytest.mark.parametrize(
    "name",
    [
        "statement.mt940",
        "overlap.mt940",
        "two_accounts.mt940",
        "reused_monthly.mt940",
        "reused_export.mt940",
        "overlap_in_one.mt940",
        "overlap_shifted.mt940",
    ],
)
def test_acceptance_copies_match(name: str) -> None:
    # The acceptance suite reads its own copies, so they must not drift from these.
    copy = FIXTURES.parents[1] / "acceptance" / "fixtures" / "statements" / name
    assert copy.read_bytes() == fixture(name)
