from datetime import date
from pathlib import Path

import pytest

from connections.connectors.files import IMPORTERS, importer_for
from connections.connectors.files.mt940 import MT940_IMPORTER
from connections.connectors.files.ubs_card_csv import UBS_CARD_CSV_IMPORTER
from connections.domain.statements import (
    Rejected,
    StatementError,
    occurrences,
    statement_account_id,
)
from ledger.domain.dedupe import dedupe_hash

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "ubs_card_csv"
ACCOUNT = "1234 5678 9012"
SWISSCARD_HEADER = (
    '"Transaction date","Description","Merchant","Card number","Currency","Amount",'
    '"Foreign Currency","Amount in foreign currency","Debit/Credit","Status",'
    '"Merchant Category","Registered Category"\n'
)


def fixture(name: str = "card.csv") -> bytes:
    return (FIXTURES / name).read_bytes()


def edited(old: str, new: str, name: str = "card.csv") -> bytes:
    text = fixture(name).decode("latin-1")
    assert old in text
    return text.replace(old, new, 1).encode("latin-1")


def refusal(data: bytes) -> str:
    with pytest.raises(StatementError) as caught:
        UBS_CARD_CSV_IMPORTER.parse(data)
    return caught.value.code


def test_detects_the_export_and_an_excel_resave() -> None:
    assert UBS_CARD_CSV_IMPORTER.detect("a.csv", fixture())
    assert importer_for("a.csv", fixture()) is UBS_CARD_CSV_IMPORTER
    text = fixture().decode("latin-1").removeprefix("sep=;\n")
    resaved = b"\xef\xbb\xbf" + text.replace("\n", "\r\n").encode("utf-8")
    assert UBS_CARD_CSV_IMPORTER.detect("a.csv", resaved)


def test_resave_parses_like_the_original() -> None:
    text = fixture().decode("latin-1").removeprefix("sep=;\n")
    resaved = b"\xef\xbb\xbf" + text.replace("\n", "\r\n").encode("utf-8")
    assert UBS_CARD_CSV_IMPORTER.parse(resaved) == UBS_CARD_CSV_IMPORTER.parse(fixture())


def test_does_not_detect_other_files() -> None:
    assert not UBS_CARD_CSV_IMPORTER.detect("a.csv", SWISSCARD_HEADER.encode())
    assert not UBS_CARD_CSV_IMPORTER.detect("a.csv", fixture("layout_changed.csv"))
    assert not UBS_CARD_CSV_IMPORTER.detect("a.csv", b"")
    assert not UBS_CARD_CSV_IMPORTER.detect("a.csv", b"\xff\xfe\x00")
    assert not UBS_CARD_CSV_IMPORTER.detect("a.sta", b":20:ABC\n")
    assert not MT940_IMPORTER.detect("a.csv", fixture())
    assert len(IMPORTERS) == len({i.format for i in IMPORTERS})


def test_layout_change_is_unknown_format() -> None:
    with pytest.raises(StatementError) as caught:
        importer_for("a.csv", fixture("layout_changed.csv"))
    assert caught.value.code == "unknown_format"
    assert refusal(fixture("layout_changed.csv")) == "bad_file"


def test_a_missing_column_is_not_detected() -> None:
    data = edited(";Sector", "")
    assert not UBS_CARD_CSV_IMPORTER.detect("a.csv", data)


def test_parses_the_rows() -> None:
    statement = UBS_CARD_CSV_IMPORTER.parse(fixture())
    assert statement.format == "ubs_card_csv"
    [account] = statement.accounts
    assert account.external_id == statement_account_id("ubs_card_csv", ACCOUNT)
    assert account.name == "Account …9012"
    assert account.type == "card"
    assert account.currency == "CHF"
    assert account.closing is None
    assert account.rejected == []
    rows = account.rows
    assert [r.amount for r in rows] == [-2000, -5000, -450, -450, 30000]
    assert {r.currency for r in rows} == {"CHF"}
    assert [r.value_on for r in rows] == [
        date(2026, 10, 3),
        date(2026, 10, 6),
        date(2026, 10, 8),
        date(2026, 10, 8),
        date(2026, 10, 11),
    ]
    assert [r.booked_on for r in rows] == [
        date(2026, 10, 4),
        date(2026, 10, 7),
        date(2026, 10, 9),
        date(2026, 10, 9),
        date(2026, 10, 11),
    ]
    assert [(r.original_amount, r.original_currency) for r in rows] == [
        (-1800, "GBP"),
        (-23000, "RON"),
        (None, ""),
        (None, ""),
        (None, ""),
    ]
    assert rows[0].description == "Café Zéro London"
    assert rows[0].merchant_raw == "Café Zéro London"
    assert [r.external_id for r in rows] == [None] * 5
    assert (account.since, account.until) == (date(2026, 10, 4), date(2026, 10, 11))


def test_identical_rows_get_distinct_keys() -> None:
    [account] = UBS_CARD_CSV_IMPORTER.parse(fixture()).accounts
    assert occurrences(account.rows) == [0, 0, 0, 1, 0]
    hashes = {
        dedupe_hash(
            external_id=r.external_id,
            booked_on=r.booked_on,
            amount=r.amount,
            currency=r.currency,
            description=r.description,
            occurrence=n,
        )
        for r, n in zip(account.rows[2:4], occurrences(account.rows)[2:4], strict=True)
    }
    assert len(hashes) == 2


@pytest.mark.parametrize(
    ("debit", "expected"),
    [("1'234.50", -123450), ("1,234.50", -123450), ("0.05", -5), ("7", -700)],
)
def test_thousands_separators(debit: str, expected: int) -> None:
    data = edited(";20.00;;04.10.2026", f";{debit};;04.10.2026")
    [account] = UBS_CARD_CSV_IMPORTER.parse(data).accounts
    assert account.rows[0].amount == expected


def test_original_amount_takes_the_rows_sign_and_separators() -> None:
    data = edited(";18.00;GBP;", ";1'018.00;GBP;")
    [account] = UBS_CARD_CSV_IMPORTER.parse(data).accounts
    assert account.rows[0].original_amount == -101800
    refund = edited(";300.00;CHF;;CHF;;300.00", ";300.00;EUR;;CHF;;300.00")
    [account] = UBS_CARD_CSV_IMPORTER.parse(refund).accounts
    assert (account.rows[4].amount, account.rows[4].original_amount) == (30000, 30000)
    assert account.rows[4].original_currency == "EUR"


def test_an_original_currency_equal_to_the_rows_is_dropped_whatever_its_case() -> None:
    [account] = UBS_CARD_CSV_IMPORTER.parse(edited(";18.00;GBP;", ";18.00;chf;")).accounts
    assert (account.rows[0].original_amount, account.rows[0].original_currency) == (None, "")
    [account] = UBS_CARD_CSV_IMPORTER.parse(edited(";18.00;GBP;", ";18.00;gbp;")).accounts
    assert (account.rows[0].original_amount, account.rows[0].original_currency) == (-1800, "GBP")


@pytest.mark.parametrize(
    ("old", "new"),
    [
        (";18.00;GBP;1.1111;CHF;20.00;;", ";18.00;GBP;1.1111;CHF;0.00;;"),
        (";18.00;GBP;1.1111;CHF;20.00;;", ";0.00;GBP;1.1111;CHF;20.00;;"),
    ],
)
def test_a_zero_on_one_side_of_a_foreign_row_drops_the_original(old: str, new: str) -> None:
    [account] = UBS_CARD_CSV_IMPORTER.parse(edited(old, new)).accounts
    row = account.rows[0]
    assert (row.original_amount, row.original_currency) == (None, "")
    assert account.rejected == []


def test_a_zero_credit_with_a_foreign_amount_drops_the_original() -> None:
    data = edited(";300.00;CHF;;CHF;;300.00", ";9.00;EUR;;CHF;;0.00")
    [account] = UBS_CARD_CSV_IMPORTER.parse(data).accounts
    assert (account.rows[4].amount, account.rows[4].original_amount) == (0, None)


def test_a_row_in_another_currency_than_its_account_is_rejected() -> None:
    data = edited(";CHF;;300.00;", ";EUR;;300.00;")
    [account] = UBS_CARD_CSV_IMPORTER.parse(data).accounts
    assert account.rejected == [Rejected(4, "bad_currency")]
    assert len(account.rows) == 4


def test_a_negative_debit_is_not_read_as_a_credit() -> None:
    [account] = UBS_CARD_CSV_IMPORTER.parse(edited(";20.00;;04", ";-20.00;;04")).accounts
    assert account.rejected == [Rejected(0, "bad_row")]


def test_both_debit_and_credit_is_rejected() -> None:
    data = edited(";CHF;4.50;;09.10.2026", ";CHF;4.50;4.50;09.10.2026")
    [account] = UBS_CARD_CSV_IMPORTER.parse(data).accounts
    assert account.rejected == [Rejected(2, "ambiguous_direction")]
    assert len(account.rows) == 4


def test_neither_debit_nor_credit_is_a_bad_row() -> None:
    data = edited(";CHF;4.50;;09.10.2026", ";CHF;;;09.10.2026")
    [account] = UBS_CARD_CSV_IMPORTER.parse(data).accounts
    assert account.rejected == [Rejected(2, "bad_row")]
    assert len(account.rows) == 4


@pytest.mark.parametrize(
    ("old", "new", "reason"),
    [
        (";20.00;;04.10.2026", ";20.001;;04.10.2026", "bad_precision"),
        (";20.00;;04.10.2026", ";abc;;04.10.2026", "bad_row"),
        (";20.00;;04.10.2026", ";20.00;;31.02.2026", "bad_row"),
        (";20.00;;04.10.2026", ";20.00;;", "bad_row"),
        ("03.10.2026;Café", "2026-10-03;Café", "bad_row"),
        (";CHF;20.00", ";CH;20.00", "bad_currency"),
        (";18.00;GBP", ";18.00;XX", "bad_currency"),
        (";18.00;GBP", ";;GBP", "bad_row"),
    ],
)
def test_bad_rows_are_rejected_and_the_rest_import(old: str, new: str, reason: str) -> None:
    [account] = UBS_CARD_CSV_IMPORTER.parse(edited(old, new)).accounts
    assert account.rejected == [Rejected(0, reason)]
    assert [r.amount for r in account.rows] == [-5000, -450, -450, 30000]


def test_total_lines_are_neither_rows_nor_rejections() -> None:
    [account] = UBS_CARD_CSV_IMPORTER.parse(fixture()).accounts
    assert len(account.rows) == 5
    assert account.rejected == []


def test_stops_at_the_first_blank_line() -> None:
    # Whatever follows the blank line is a summary, even if it looks like a row.
    data = fixture() + b"1234 5678 9012;x;y;03.10.2026;Late;s;1.00;CHF;;CHF;1.00;;04.10.2026\n"
    [account] = UBS_CARD_CSV_IMPORTER.parse(data).accounts
    assert len(account.rows) == 5


def test_excel_blank_line_made_of_separators_also_stops() -> None:
    data = edited("\n\nTotal", "\n;;;;;;;;;;;;\nTotal")
    [account] = UBS_CARD_CSV_IMPORTER.parse(data).accounts
    assert (len(account.rows), account.rejected) == (5, [])


@pytest.mark.parametrize("label", ["Total", "TOTAL", "Total CHF"])
def test_total_line_without_a_blank_line_before_it_is_skipped(label: str) -> None:
    data = edited("\n\nTotal", f"\n{label}")
    [account] = UBS_CARD_CSV_IMPORTER.parse(data).accounts
    assert (len(account.rows), account.rejected) == (5, [])


@pytest.mark.parametrize("cell", ["1234-5678", "", "Anna Muster"])
def test_a_row_with_a_malformed_account_number_is_rejected(cell: str) -> None:
    data = edited("1234 5678 9012;5100 00XX XXXX 0001;Anna Muster;06.10", f"{cell};x;y;06.10")
    [account] = UBS_CARD_CSV_IMPORTER.parse(data).accounts
    assert account.rejected == [Rejected(1, "bad_row")]
    assert [r.amount for r in account.rows] == [-2000, -450, -450, 30000]


def test_rejection_index_counts_a_malformed_account_row_before_it() -> None:
    data = edited("1234 5678 9012;5100 00XX XXXX 0001;Anna Muster;03.10", "??;x;y;03.10")
    data = data.replace(b";CHF;;300.00;", b";EUR;;300.00;")
    [account] = UBS_CARD_CSV_IMPORTER.parse(data).accounts
    assert account.rejected == [Rejected(0, "bad_row"), Rejected(4, "bad_currency")]
    assert [r.amount for r in account.rows] == [-5000, -450, -450]


def test_a_malformed_account_row_goes_to_the_first_account_of_two() -> None:
    data = edited(
        "1234 5678 9012;5100 00XX XXXX 0001;Anna Muster;11.10",
        "9999 8888 7777;5100 00XX XXXX 0002;Anna Muster;11.10",
    )
    data = data.replace(b"1234 5678 9012;5100 00XX XXXX 0001;Anna Muster;06.10", b"x;y;z;06.10")
    first, second = UBS_CARD_CSV_IMPORTER.parse(data).accounts
    assert first.rejected == [Rejected(1, "bad_row")]
    assert second.rejected == []


def test_a_file_of_only_malformed_account_rows_has_no_valid_rows() -> None:
    lines = fixture().decode("latin-1").split("\n")
    broken = [line.replace("1234 5678 9012", "n/a") for line in lines[2:7]]
    assert refusal("\n".join([*lines[:2], *broken, ""]).encode("latin-1")) == "no_valid_rows"


def test_two_accounts_in_one_file() -> None:
    data = edited(
        "1234 5678 9012;5100 00XX XXXX 0001;Anna Muster;11.10",
        "9999 8888 7777;5100 00XX XXXX 0002;Anna Muster;11.10",
    )
    statement = UBS_CARD_CSV_IMPORTER.parse(data)
    assert [a.name for a in statement.accounts] == ["Account …9012", "Account …7777"]
    assert [len(a.rows) for a in statement.accounts] == [4, 1]


def test_header_only_file_has_no_accounts() -> None:
    assert refusal(fixture("empty.csv")) == "no_accounts"


def test_header_only_resave_has_no_accounts() -> None:
    text = fixture("empty.csv").decode("latin-1").removeprefix("sep=;\n")
    assert refusal(b"\xef\xbb\xbf" + text.replace("\n", "\r\n").encode()) == "no_accounts"


def test_a_file_where_every_row_is_rejected_has_no_valid_rows() -> None:
    assert refusal(fixture("all_rejected.csv")) == "no_valid_rows"
    lines = fixture().decode("latin-1").split("\n")
    head = "\n".join(lines[:3]).replace(";20.00;;", ";;;") + "\n"
    assert refusal(head.encode("latin-1")) == "no_valid_rows"


def test_an_all_rejected_accounts_rejections_go_to_the_first_kept_account() -> None:
    # The second account keeps no rows, so it isn't imported, but its rejections still
    # count: otherwise the import would report a clean file and mark the connection ok.
    lines = fixture().decode("latin-1").split("\n")
    other = lines[2].replace("1234 5678 9012", "9999 8888 7777")
    bad = other.replace(";20.00;;", ";;;")
    both = other.replace(";20.00;;", ";20.00;20.00;")
    data = "\n".join([*lines[:2], bad, *lines[2:4], both, *lines[4:]]).encode("latin-1")
    [account] = UBS_CARD_CSV_IMPORTER.parse(data).accounts
    assert account.name == "Account …9012"
    assert account.rejected == [Rejected(0, "bad_row"), Rejected(3, "ambiguous_direction")]
    assert len(account.rows) == 5


def test_unreadable_bytes_are_bad_file() -> None:
    assert refusal(b"\xff\xfe\x00\x00") == "bad_file"
