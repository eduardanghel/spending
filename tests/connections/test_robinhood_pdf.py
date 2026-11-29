from datetime import date
from pathlib import Path

import pytest
from fpdf import FPDF

from connections.connectors.files import importer_for
from connections.connectors.files.alpian_pdf import ALPIAN_PDF_IMPORTER
from connections.connectors.files.robinhood_pdf import ROBINHOOD_PDF_IMPORTER
from connections.domain.statements import StatementBalance, StatementError, statement_account_id

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"


def fixture(name: str = "statement.pdf", folder: str = "robinhood_pdf") -> bytes:
    return (FIXTURES / folder / name).read_bytes()


def refusal(data: bytes) -> str:
    with pytest.raises(StatementError) as caught:
        ROBINHOOD_PDF_IMPORTER.parse(data)
    return caught.value.code


def test_detects_the_statement_and_only_it() -> None:
    assert ROBINHOOD_PDF_IMPORTER.detect("s.pdf", fixture())
    assert importer_for("s.pdf", fixture()) is ROBINHOOD_PDF_IMPORTER
    assert importer_for("s.pdf", fixture(folder="alpian_pdf")) is ALPIAN_PDF_IMPORTER
    assert not ROBINHOOD_PDF_IMPORTER.detect("s.pdf", fixture(folder="alpian_pdf"))
    assert not ROBINHOOD_PDF_IMPORTER.detect("s.csv", b"a,b\n")
    assert not ROBINHOOD_PDF_IMPORTER.detect("s.pdf", b"%PDF-1.7 truncated")
    assert not ROBINHOOD_PDF_IMPORTER.detect("s.pdf", b"")


def test_one_broker_account_with_the_closing_value() -> None:
    statement = ROBINHOOD_PDF_IMPORTER.parse(fixture())
    assert statement.format == "robinhood_pdf"
    [account] = statement.accounts
    assert account.external_id == statement_account_id("robinhood_pdf", "********0003")
    assert account.name == "Account …0003"
    assert account.type == "broker"
    assert account.currency == "USD"
    assert account.rows == []
    assert account.rejected == []
    assert account.closing == StatementBalance(date(2026, 10, 31), 123456, "USD")
    assert account.skipped == {"activity_ignored": 0}


def test_dates_are_day_first() -> None:
    [account] = ROBINHOOD_PDF_IMPORTER.parse(fixture()).accounts
    assert account.until == date(2026, 10, 31)
    assert account.since == date(2026, 10, 1)


def test_totals_that_do_not_add_up_are_refused() -> None:
    assert refusal(fixture("bad_total.pdf")) == "balance_mismatch"


def test_other_files_are_bad() -> None:
    assert refusal(fixture(folder="alpian_pdf")) == "bad_file"
    assert refusal(b"not a pdf") == "bad_file"


def test_more_than_twenty_pages_is_too_large() -> None:
    pdf = FPDF()
    pdf.set_font("Helvetica", size=8)
    for _ in range(21):
        pdf.add_page()
        pdf.text(20, 20, "Account Summary")
    assert refusal(bytes(pdf.output())) == "too_large"


SUMMARY: list[tuple[str, str, str]] = [
    ("Brokerage Cash Balance", "$150.00", "$200.00"),
    ("Deposit Sweep Balance", "$30.00", "$34.56"),
    ("Total Securities", "$900.00", "$1,000.00"),
    ("Portfolio Value", "$1,080.00", "$1,234.56"),
]


def drawn(summary: list[tuple[str, str, str]], opening_x: float = 311.8, third: str = "") -> bytes:
    """The fixture's page 1 layout with other summary lines."""
    pdf = FPDF(unit="pt")
    pdf.core_fonts_encoding = "windows-1252"  # so a euro sign can be drawn
    pdf.set_font("Helvetica", size=10)
    pdf.add_page()
    pdf.text(56.7, 70, "Account Summary")
    pdf.text(56.7, 100, "01/10/2026 to 31/10/2026")
    pdf.text(56.7, 117, "Account ********0003")
    pdf.text(311.8, 157, "Opening")
    pdf.text(425.2, 157, "Closing")
    for i, (label, opening, closing) in enumerate(summary):
        y = 177 + 17 * i
        pdf.text(56.7, y, label)
        pdf.text(opening_x, y, opening)
        pdf.text(425.2, y, closing)
        if third:
            pdf.text(520, y, third)
    return bytes(pdf.output())


def test_the_drawn_layout_matches_the_fixture() -> None:
    [account] = ROBINHOOD_PDF_IMPORTER.parse(drawn(SUMMARY)).accounts
    assert account.closing == StatementBalance(date(2026, 10, 31), 123456, "USD")


def test_opening_column_that_does_not_add_up_is_refused() -> None:
    summary = [*SUMMARY[:3], ("Portfolio Value", "$1,080.01", "$1,234.56")]
    assert refusal(drawn(summary)) == "balance_mismatch"


def test_a_missing_summary_line_is_bad() -> None:
    assert refusal(drawn(SUMMARY[:2] + SUMMARY[3:])) == "bad_file"


def test_a_duplicated_summary_line_is_bad() -> None:
    assert refusal(drawn([*SUMMARY, SUMMARY[1]])) == "bad_file"


def test_a_value_left_of_both_columns_is_bad() -> None:
    assert refusal(drawn(SUMMARY, opening_x=200)) == "bad_file"


def test_a_third_column_is_not_read_as_the_closing_value() -> None:
    # The extra value lands in the closing cell, which then no longer parses as one amount.
    assert refusal(drawn(SUMMARY, third="$5.00")) == "bad_file"


def test_a_pound_statement_is_not_read_as_dollars() -> None:
    pounds = [(label, o.replace("$", "£"), c.replace("$", "£")) for label, o, c in SUMMARY]
    assert refusal(drawn(pounds)) == "bad_file"


def test_a_negative_cash_balance_that_adds_up_imports() -> None:
    # A margin debit: the cash line is below zero and the parts still add up.
    summary = [
        ("Brokerage Cash Balance", "-$150.00", "-$200.00"),
        SUMMARY[1],
        SUMMARY[2],
        ("Portfolio Value", "$780.00", "$834.56"),
    ]
    [account] = ROBINHOOD_PDF_IMPORTER.parse(drawn(summary)).accounts
    assert account.closing == StatementBalance(date(2026, 10, 31), 83456, "USD")


def test_a_negative_portfolio_value_imports() -> None:
    summary = [
        ("Brokerage Cash Balance", "-$1,500.00", "-$2,000.00"),
        SUMMARY[1],
        SUMMARY[2],
        ("Portfolio Value", "-$570.00", "-$965.44"),
    ]
    [account] = ROBINHOOD_PDF_IMPORTER.parse(drawn(summary)).accounts
    assert account.closing == StatementBalance(date(2026, 10, 31), -96544, "USD")


@pytest.mark.parametrize(
    ("cash", "value"),
    [
        ("-$200.00", "$1,234.56"),  # the sign ignored: the total still counts it as cash
        ("-$200.00", "$834.57"),  # one cent off
        ("$200.00", "$834.56"),  # the sign lost from the part
    ],
)
def test_a_negative_part_that_does_not_add_up_is_refused(cash: str, value: str) -> None:
    summary = [
        ("Brokerage Cash Balance", "$150.00", cash),
        SUMMARY[1],
        SUMMARY[2],
        ("Portfolio Value", "$1,080.00", value),
    ]
    assert refusal(drawn(summary)) == "balance_mismatch"


@pytest.mark.parametrize("cash", ["-£200.00", "£-200.00", "-€200.00", "$-200.00", "-200.00"])
def test_a_negative_value_in_another_currency_or_layout_is_bad(cash: str) -> None:
    summary = [
        ("Brokerage Cash Balance", "$150.00", cash),
        SUMMARY[1],
        SUMMARY[2],
        ("Portfolio Value", "$1,080.00", "$834.56"),
    ]
    assert refusal(drawn(summary)) == "bad_file"
