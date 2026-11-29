from datetime import date
from pathlib import Path

import pytest

from connections.connectors.files import IMPORTERS, importer_for
from connections.connectors.files.swisscard_csv import SWISSCARD_CSV_IMPORTER
from connections.connectors.files.ubs_card_csv import UBS_CARD_CSV_IMPORTER
from connections.domain.statements import Rejected, StatementError, statement_account_id

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"
CARD = "3700 00**** *0002"


def fixture(name: str = "card.csv") -> bytes:
    return (FIXTURES / "swisscard_csv" / name).read_bytes()


def edited(old: str, new: str, name: str = "card.csv") -> bytes:
    text = fixture(name).decode("utf-8")
    assert old in text
    return text.replace(old, new, 1).encode("utf-8")


def refusal(data: bytes) -> str:
    with pytest.raises(StatementError) as caught:
        SWISSCARD_CSV_IMPORTER.parse(data)
    return caught.value.code


def test_parses_the_posted_rows() -> None:
    statement = SWISSCARD_CSV_IMPORTER.parse(fixture())
    assert statement.format == "swisscard_csv"
    [account] = statement.accounts
    assert account.external_id == statement_account_id("swisscard_csv", CARD)
    assert account.name == "Card …0002"
    assert account.type == "card"
    assert account.currency == "CHF"
    assert account.closing is None
    assert account.rejected == []
    assert account.skipped == {"pending_skipped": 1}
    rows = account.rows
    assert [r.amount for r in rows] == [-300, -1240, 1000]
    assert {r.currency for r in rows} == {"CHF"}
    assert [r.booked_on for r in rows] == [date(2026, 10, 3), date(2026, 10, 5), date(2026, 10, 7)]
    assert rows[0].merchant_raw == "Cafe Uno"
    assert rows[0].description == "Cafe Uno, LONDON"
    assert [(r.original_amount, r.original_currency) for r in rows] == [
        (-260, "GBP"),
        (None, ""),
        (None, ""),
    ]
    assert [r.external_id for r in rows] == [None] * 3
    assert (account.since, account.until) == (date(2026, 10, 3), date(2026, 10, 7))


def test_excel_resave_parses_identically() -> None:
    resaved = fixture("card_bom_crlf.csv")
    assert resaved.startswith(b"\xef\xbb\xbf") and b"\r\n" in resaved
    assert SWISSCARD_CSV_IMPORTER.detect("a.csv", resaved)
    assert SWISSCARD_CSV_IMPORTER.parse(resaved) == SWISSCARD_CSV_IMPORTER.parse(fixture())


def test_a_sep_line_is_tolerated() -> None:
    data = b"sep=,\r\n" + fixture("card_bom_crlf.csv").removeprefix(b"\xef\xbb\xbf")
    assert SWISSCARD_CSV_IMPORTER.parse(data) == SWISSCARD_CSV_IMPORTER.parse(fixture())


def test_detection_is_exclusive_with_the_ubs_card_file() -> None:
    ubs = (FIXTURES / "ubs_card_csv" / "card.csv").read_bytes()
    assert importer_for("a.csv", fixture()) is SWISSCARD_CSV_IMPORTER
    assert importer_for("a.csv", ubs) is UBS_CARD_CSV_IMPORTER
    assert not SWISSCARD_CSV_IMPORTER.detect("a.csv", ubs)
    assert not UBS_CARD_CSV_IMPORTER.detect("a.csv", fixture())
    assert not UBS_CARD_CSV_IMPORTER.detect("a.csv", fixture("card_bom_crlf.csv"))
    assert len(IMPORTERS) == len({i.format for i in IMPORTERS})


def test_does_not_detect_other_files() -> None:
    assert not SWISSCARD_CSV_IMPORTER.detect("a.csv", b"")
    assert not SWISSCARD_CSV_IMPORTER.detect("a.csv", b"\xff\xfe\x00")
    assert not SWISSCARD_CSV_IMPORTER.detect("a.sta", b":20:ABC\n")
    assert not SWISSCARD_CSV_IMPORTER.detect("a.csv", fixture("layout_changed.csv"))


def test_layout_change_is_unknown_format() -> None:
    with pytest.raises(StatementError) as caught:
        importer_for("a.csv", fixture("layout_changed.csv"))
    assert caught.value.code == "unknown_format"
    assert refusal(fixture("layout_changed.csv")) == "bad_file"


def test_a_missing_column_is_not_detected() -> None:
    assert not SWISSCARD_CSV_IMPORTER.detect("a.csv", edited(',"Registered Category"', ""))


def test_header_only_file_has_no_accounts() -> None:
    assert refusal(fixture("empty.csv")) == "no_accounts"


def test_a_file_of_only_pending_rows_is_refused_as_only_pending() -> None:
    # The file names a card, so `no_accounts` would tell the user something untrue.
    lines = fixture().decode().splitlines(keepends=True)
    assert refusal("".join([lines[0], lines[4]]).encode()) == "only_pending"
    cardless = lines[4].replace('"3700 00**** *0002"', '""')
    assert refusal("".join([lines[0], lines[4], cardless]).encode()) == "only_pending"
    assert refusal("".join([lines[0], cardless]).encode()) == "only_pending"


def test_a_file_where_every_row_is_rejected_has_no_valid_rows() -> None:
    # One pending row and two rejected ones: nothing to import, and the reason is the rows.
    assert refusal(fixture("all_rejected.csv")) == "no_valid_rows"
    lines = fixture().decode().splitlines(keepends=True)
    bad = lines[2].replace('"Debit","Posted"', '"Debit","Booked"')
    assert refusal("".join([lines[0], bad]).encode()) == "no_valid_rows"


def test_unreadable_bytes_are_bad_file() -> None:
    assert refusal(b"\xff\xfe\x00\x00") == "bad_file"


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ('"3.00","GBP"', '"-3.00","GBP"'),  # debit with a negative amount
        ('"-10.00","","","Credit"', '"10.00","","","Credit"'),  # credit with a positive one
    ],
)
def test_amount_sign_must_agree_with_direction(old: str, new: str) -> None:
    [account] = SWISSCARD_CSV_IMPORTER.parse(edited(old, new)).accounts
    assert len(account.rejected) == 1
    assert account.rejected[0].reason == "amount_mismatch"
    assert len(account.rows) == 2


def test_rejection_index_counts_data_rows_in_file_order() -> None:
    data = edited('"12.40"', '"-12.40"')
    [account] = SWISSCARD_CSV_IMPORTER.parse(data).accounts
    assert account.rejected == [Rejected(1, "amount_mismatch")]
    assert [r.amount for r in account.rows] == [-300, 1000]


def test_a_zero_credit_is_accepted() -> None:
    [account] = SWISSCARD_CSV_IMPORTER.parse(edited('"-10.00"', '"-0.00"')).accounts
    assert account.rows[2].amount == 0


@pytest.mark.parametrize(
    ("old", "new", "reason"),
    [
        ('"3.00"', '"3.001"', "bad_precision"),
        ('"3.00"', '"abc"', "bad_row"),
        ('"3.00"', '""', "bad_row"),
        ('"03.10.2026"', '"2026-10-03"', "bad_row"),
        ('"03.10.2026"', '"31.02.2026"', "bad_row"),
        ('"CHF","3.00"', '"CH","3.00"', "bad_currency"),
        ('"GBP","2.60"', '"XX","2.60"', "bad_currency"),
        ('"GBP","2.60"', '"GBP",""', "bad_row"),
        ('"Debit","Posted","Restaurants"', '"Sideways","Posted","Restaurants"', "bad_row"),
        ('"Debit","Posted","Restaurants"', '"Debit","Booked","Restaurants"', "bad_row"),
        ('"Debit","Posted","Restaurants"', '"","Posted","Restaurants"', "bad_row"),
    ],
)
def test_bad_rows_are_rejected_and_the_rest_import(old: str, new: str, reason: str) -> None:
    [account] = SWISSCARD_CSV_IMPORTER.parse(edited(old, new)).accounts
    assert account.rejected == [Rejected(0, reason)]
    assert [r.amount for r in account.rows] == [-1240, 1000]


def test_a_wrong_width_row_is_rejected_under_its_card() -> None:
    data = edited('"Debit","Posted","Restaurants","Eating places"', '"Debit","Posted"')
    [account] = SWISSCARD_CSV_IMPORTER.parse(data).accounts
    assert account.rejected == [Rejected(0, "bad_row")]
    assert [r.amount for r in account.rows] == [-1240, 1000]
    wider = edited('"Eating places"\n"05', '"Eating places","x"\n"05')
    [account] = SWISSCARD_CSV_IMPORTER.parse(wider).accounts
    assert account.rejected == [Rejected(0, "bad_row")]


def test_a_row_too_short_to_have_a_card_refuses_the_file() -> None:
    data = edited('"03.10.2026","Cafe Uno, LONDON","Cafe Uno"', '"03.10.2026","Cafe Uno"')
    assert refusal(data) == "bad_file"


def test_a_pending_row_without_a_card_number_is_skipped_and_counted() -> None:
    data = edited('"Cafe Due","3700 00**** *0002"', '"Cafe Due",""')
    [account] = SWISSCARD_CSV_IMPORTER.parse(data).accounts
    assert [r.amount for r in account.rows] == [-300, -1240, 1000]
    assert account.rejected == []
    assert account.skipped == {"pending_skipped": 1}


def test_a_cardless_pending_row_counts_on_the_first_card_of_two() -> None:
    data = edited('"Cafe Due","3700 00**** *0002"', '"Cafe Due",""')
    data = data.replace(b'"3700 00**** *0002","CHF","3.00"', b'"3700 00**** *0003","CHF","3.00"')
    first, second = SWISSCARD_CSV_IMPORTER.parse(data).accounts
    assert [first.name, second.name] == ["Card …0003", "Card …0002"]
    assert (first.skipped, second.skipped) == ({"pending_skipped": 1}, {})


def test_rejection_index_counts_pending_rows_before_it() -> None:
    lines = fixture().decode().splitlines(keepends=True)
    cardless = lines[4].replace('"3700 00**** *0002"', '""')
    bad = lines[2].replace('"12.40"', '"-12.40"')
    data = "".join([lines[0], cardless, lines[4], bad, lines[1]]).encode()
    [account] = SWISSCARD_CSV_IMPORTER.parse(data).accounts
    assert account.rejected == [Rejected(2, "amount_mismatch")]
    assert account.skipped == {"pending_skipped": 2}
    assert [r.amount for r in account.rows] == [-300]


def test_a_row_in_another_currency_than_its_card_is_rejected() -> None:
    data = edited('"CHF","12.40"', '"EUR","12.40"')
    [account] = SWISSCARD_CSV_IMPORTER.parse(data).accounts
    assert account.rejected == [Rejected(1, "bad_currency")]
    assert [r.amount for r in account.rows] == [-300, 1000]


def test_foreign_currency_is_compared_after_normalising_case() -> None:
    same = edited('"CHF","3.00","GBP","2.60"', '"chf","3.00","CHF","2.60"')
    [account] = SWISSCARD_CSV_IMPORTER.parse(same).accounts
    assert (account.rows[0].original_amount, account.rows[0].original_currency) == (None, "")
    lower = edited('"GBP","2.60"', '"gbp","2.60"')
    [account] = SWISSCARD_CSV_IMPORTER.parse(lower).accounts
    assert (account.rows[0].original_amount, account.rows[0].original_currency) == (-260, "GBP")


def test_foreign_amount_takes_the_rows_sign_and_separators() -> None:
    data = edited('"GBP","2.60"', '"GBP","-1,002.60"')
    [account] = SWISSCARD_CSV_IMPORTER.parse(data).accounts
    assert account.rows[0].original_amount == -100260
    refund = edited('"-10.00","","","Credit"', '"-10.00","EUR","9.00","Credit"')
    [account] = SWISSCARD_CSV_IMPORTER.parse(refund).accounts
    assert (account.rows[2].amount, account.rows[2].original_amount) == (1000, 900)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ('"CHF","3.00","GBP","2.60"', '"CHF","0.00","GBP","2.60"'),
        ('"CHF","3.00","GBP","2.60"', '"CHF","3.00","GBP","0.00"'),
    ],
)
def test_a_zero_on_one_side_of_a_foreign_debit_drops_the_original(old: str, new: str) -> None:
    [account] = SWISSCARD_CSV_IMPORTER.parse(edited(old, new)).accounts
    row = account.rows[0]
    assert (row.original_amount, row.original_currency) == (None, "")
    assert account.rejected == []


def test_a_negative_zero_credit_with_a_foreign_amount_drops_the_original() -> None:
    data = edited('"-10.00","","","Credit"', '"-0.00","EUR","9.00","Credit"')
    [account] = SWISSCARD_CSV_IMPORTER.parse(data).accounts
    row = account.rows[2]
    assert (row.amount, row.original_amount, row.original_currency) == (0, None, "")


@pytest.mark.parametrize(("amount", "expected"), [("1'234.50", -123450), ("1,234.50", -123450)])
def test_thousands_separators(amount: str, expected: int) -> None:
    [account] = SWISSCARD_CSV_IMPORTER.parse(edited('"3.00"', f'"{amount}"')).accounts
    assert account.rows[0].amount == expected


def test_an_all_rejected_cards_rejections_and_pending_go_to_the_first_kept_card() -> None:
    # The second card keeps no rows, so it isn't imported, but what it held still counts:
    # otherwise the import would report a clean file and mark the connection ok.
    lines = fixture().decode().splitlines(keepends=True)
    other = [line.replace("*0002", "*0003") for line in lines]
    bad = other[2].replace('"12.40"', '"-12.40"')
    credit = other[3].replace('"-10.00"', '"10.00"')
    data = "".join([lines[0], bad, *lines[1:4], other[4], credit]).encode()
    [account] = SWISSCARD_CSV_IMPORTER.parse(data).accounts
    assert account.name == "Card …0002"
    assert account.rejected == [Rejected(0, "amount_mismatch"), Rejected(5, "amount_mismatch")]
    assert account.skipped == {"pending_skipped": 1}
    assert [r.amount for r in account.rows] == [-300, -1240, 1000]


def test_two_cards_in_one_file() -> None:
    data = edited('"3700 00**** *0002","CHF","12.40"', '"3700 00**** *0003","CHF","12.40"')
    statement = SWISSCARD_CSV_IMPORTER.parse(data)
    assert [a.name for a in statement.accounts] == ["Card …0002", "Card …0003"]
    assert [len(a.rows) for a in statement.accounts] == [2, 1]
    assert statement.accounts[0].skipped == {"pending_skipped": 1}


def test_a_posted_row_without_a_card_number_refuses_the_file() -> None:
    assert refusal(edited('"3700 00**** *0002","CHF","12.40"', '"","CHF","12.40"')) == "bad_file"


def test_a_merchant_falls_back_to_the_description() -> None:
    data = edited('"Cafe Uno, LONDON","Cafe Uno"', '"Cafe  Uno, LONDON",""')
    [account] = SWISSCARD_CSV_IMPORTER.parse(data).accounts
    assert account.rows[0].merchant_raw == account.rows[0].description == "Cafe Uno, LONDON"
