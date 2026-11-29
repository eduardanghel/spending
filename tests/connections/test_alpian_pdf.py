import importlib.util
from collections.abc import Sequence
from datetime import date
from pathlib import Path
from types import ModuleType

import pdfplumber
import pytest
from fpdf import FPDF

from connections.connectors.files import importer_for
from connections.connectors.files.alpian_pdf import ALPIAN_PDF_IMPORTER
from connections.domain.statements import (
    StatementBalance,
    StatementError,
    statement_account_id,
)

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"
IBAN = "CH5604835012345678009"


def fixture(name: str = "statement.pdf", folder: str = "alpian_pdf") -> bytes:
    return (FIXTURES / folder / name).read_bytes()


def refusal(data: bytes) -> str:
    with pytest.raises(StatementError) as caught:
        ALPIAN_PDF_IMPORTER.parse(data)
    return caught.value.code


def _generator() -> ModuleType:
    script = FIXTURES / "alpian_pdf" / "make_fixtures.py"
    spec = importlib.util.spec_from_file_location("make_alpian_pdf", script)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def generated(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    overview: Sequence[tuple[str, ...]],
    rows: Sequence[tuple[tuple[str, ...], str | None]],
) -> bytes:
    """The fixture layout with other values in its tables."""
    module = _generator()
    monkeypatch.setattr(module, "OVERVIEW_ROWS", list(overview))
    monkeypatch.setattr(module, "TABLE_ROWS", list(rows))
    path = tmp_path / "s.pdf"
    end_chf = next((row[4] for row in overview if row[0] == "CHF"), "")
    module._build(path, end_chf=end_chf, encoding="windows-1252")
    return path.read_bytes()


def test_detects_the_statement() -> None:
    assert ALPIAN_PDF_IMPORTER.detect("s.pdf", fixture())
    assert importer_for("s.pdf", fixture()) is ALPIAN_PDF_IMPORTER


def test_does_not_detect_other_files() -> None:
    assert not ALPIAN_PDF_IMPORTER.detect("s.pdf", fixture(folder="robinhood_pdf"))
    assert not ALPIAN_PDF_IMPORTER.detect("s.csv", b"Booking date;Value date\n")
    assert not ALPIAN_PDF_IMPORTER.detect("s.pdf", b"%PDF-1.7 truncated")
    assert not ALPIAN_PDF_IMPORTER.detect("s.pdf", b"")


def test_one_account_per_currency_with_activity_or_a_balance() -> None:
    statement = ALPIAN_PDF_IMPORTER.parse(fixture())
    assert statement.format == "alpian_pdf"
    chf, usd = statement.accounts
    assert chf.currency == "CHF"
    assert chf.type == "current"
    assert [r.amount for r in chf.rows] == [5000, -3000]
    assert {r.currency for r in chf.rows} == {"CHF"}
    assert chf.closing == StatementBalance(date(2026, 10, 31), 12000, "CHF")
    assert chf.rejected == []
    assert (chf.since, chf.until) == (date(2026, 10, 1), date(2026, 10, 31))
    assert usd.currency == "USD"
    assert usd.type == "current"
    assert usd.rows == []
    assert usd.closing == StatementBalance(date(2026, 10, 31), 1000, "USD")
    assert "EUR" not in {a.currency for a in statement.accounts}


def test_rows_carry_dates_and_text() -> None:
    chf = ALPIAN_PDF_IMPORTER.parse(fixture()).accounts[0]
    first, second = chf.rows
    assert first.booked_on == first.value_on == date(2026, 10, 5)
    assert second.booked_on == second.value_on == date(2026, 10, 20)
    assert first.merchant_raw == "A. Example"
    assert second.merchant_raw == "B. Example"
    assert "Incoming Payment" in first.description
    assert "Outgoing Local Payment" in second.description
    assert "B. Example" in second.description
    assert [r.external_id for r in chf.rows] == [None, None]


def test_account_keys_differ_per_currency_and_are_stable() -> None:
    first = ALPIAN_PDF_IMPORTER.parse(fixture()).accounts
    again = ALPIAN_PDF_IMPORTER.parse(fixture()).accounts
    assert [a.external_id for a in first] == [a.external_id for a in again]
    assert first[0].external_id != first[1].external_id
    assert first[0].external_id == statement_account_id("alpian_pdf", f"{IBAN} CHF")
    assert first[0].name.endswith("8009 CHF")


def test_overview_that_does_not_add_up_is_refused() -> None:
    assert refusal(fixture("bad_total.pdf")) == "balance_mismatch"


def test_changed_header_is_bad_file() -> None:
    assert refusal(fixture("changed_header.pdf")) == "bad_file"


def test_not_a_pdf_is_bad_file() -> None:
    assert refusal(b"not a pdf") == "bad_file"
    assert refusal(fixture(folder="robinhood_pdf")) == "bad_file"


def test_more_than_twenty_pages_is_too_large() -> None:
    pdf = FPDF()
    pdf.set_font("Helvetica", size=8)
    for _ in range(21):
        pdf.add_page()
        pdf.text(20, 20, "Account Statement")
    assert refusal(bytes(pdf.output())) == "too_large"


OVERVIEW = [
    ("CHF", "100.00", "50.00", "30.00", "120.00"),
    ("EUR", "0.00", "0.00", "0.00", "0.00"),
    ("USD", "10.00", "0.00", "0.00", "10.00"),
]
ROWS: list[tuple[tuple[str, ...], str | None]] = [
    (
        ("2026-10-05", "2026-10-05", "Incoming Payment", "A. Example", "0.00", "50.00", "150.00"),
        None,
    ),
    (
        ("2026-10-20", "2026-10-20", "Outgoing Local", "B. Example", "30.00", "0.00", "120.00"),
        "Payment",
    ),
]


def test_the_generator_reproduces_the_fixture(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = generated(tmp_path, monkeypatch, OVERVIEW, ROWS)
    assert ALPIAN_PDF_IMPORTER.parse(data) == ALPIAN_PDF_IMPORTER.parse(fixture())


def test_thousands_separators(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    overview = [("CHF", "1,000.00", "1,234.56", "30.00", "2,204.56"), OVERVIEW[1], OVERVIEW[2]]
    rows = [
        (
            ("2026-10-05", "2026-10-05", "Incoming", "A. Example", "0.00", "1,234.56", "2,234.56"),
            None,
        ),
        (
            (
                "2026-10-20",
                "2026-10-20",
                "Outgoing Local",
                "B. Example",
                "30.00",
                "0.00",
                "2,204.56",
            ),
            "Payment",
        ),
    ]
    chf = ALPIAN_PDF_IMPORTER.parse(generated(tmp_path, monkeypatch, overview, rows)).accounts[0]
    assert [r.amount for r in chf.rows] == [123456, -3000]
    assert chf.closing == StatementBalance(date(2026, 10, 31), 220456, "CHF")


def test_a_running_balance_that_does_not_follow_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rows = [
        (
            (
                "2026-10-05",
                "2026-10-05",
                "Incoming Payment",
                "A. Example",
                "0.00",
                "50.00",
                "151.00",
            ),
            None,
        ),
        ROWS[1],
    ]
    assert refusal(generated(tmp_path, monkeypatch, OVERVIEW, rows)) == "balance_mismatch"


def test_rows_that_disagree_with_the_overview_totals_are_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Start + credits - debits = end still holds, and so do the running balances, but
    # the rows add up to credits of 60.00 and debits of 40.00, not 50.00 and 30.00.
    rows = [
        (
            (
                "2026-10-05",
                "2026-10-05",
                "Incoming Payment",
                "A. Example",
                "0.00",
                "60.00",
                "160.00",
            ),
            None,
        ),
        (
            ("2026-10-20", "2026-10-20", "Outgoing Local", "B. Example", "40.00", "0.00", "120.00"),
            "Payment",
        ),
    ]
    assert refusal(generated(tmp_path, monkeypatch, OVERVIEW, rows)) == "balance_mismatch"


def test_rows_for_a_currency_missing_from_the_overview_are_bad_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = generated(tmp_path, monkeypatch, [OVERVIEW[1], OVERVIEW[2]], ROWS)
    assert refusal(data) == "bad_file"


def test_a_row_with_both_debit_and_credit_is_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    overview = [("CHF", "100.00", "60.00", "40.00", "120.00"), OVERVIEW[1], OVERVIEW[2]]
    rows = [
        (
            (
                "2026-10-05",
                "2026-10-05",
                "Incoming Payment",
                "A. Example",
                "10.00",
                "60.00",
                "150.00",
            ),
            None,
        ),
        ROWS[1],
    ]
    chf = ALPIAN_PDF_IMPORTER.parse(generated(tmp_path, monkeypatch, overview, rows)).accounts[0]
    assert [r.amount for r in chf.rows] == [-3000]
    assert [(r.index, r.reason) for r in chf.rejected] == [(0, "ambiguous_direction")]


def test_a_page_footer_inside_a_table_leaves_the_last_row_alone() -> None:
    # The footer sits in the Type and Narrative columns with nothing else on its lines,
    # just like a wrapped cell, but far below the last row.
    chf = ALPIAN_PDF_IMPORTER.parse(fixture("footer.pdf")).accounts[0]
    assert chf.rows == ALPIAN_PDF_IMPORTER.parse(fixture()).accounts[0].rows
    last = chf.rows[-1]
    assert last.merchant_raw == "B. Example"
    assert last.description == "Outgoing Local Payment: B. Example"


def test_a_table_resumes_after_a_footer_on_the_next_page(tmp_path: Path) -> None:
    # The footer ends the table for its page only: the next page's header starts it again.
    module = _generator()
    path = tmp_path / "s.pdf"
    module._build(path, footer=module.FOOTER, rows_per_page=1)
    with pdfplumber.open(path) as pdf:
        assert len(pdf.pages) == 3
    chf = ALPIAN_PDF_IMPORTER.parse(path.read_bytes()).accounts[0]
    assert chf.rows == ALPIAN_PDF_IMPORTER.parse(fixture()).accounts[0].rows


def test_a_footer_just_under_a_full_page_leaves_the_last_row_alone(tmp_path: Path) -> None:
    # The table runs down to the footer band, so the footer is barely below the wrap.
    module = _generator()
    path = tmp_path / "s.pdf"
    module._build(path, footer=module.FOOTER, first_row=268)
    chf = ALPIAN_PDF_IMPORTER.parse(path.read_bytes()).accounts[0]
    assert chf.rows == ALPIAN_PDF_IMPORTER.parse(fixture()).accounts[0].rows


def test_a_wrapped_cell_further_down_still_joins_its_row(tmp_path: Path) -> None:
    # Twice the fixture's spacing: only the footer band, not distance, marks a footer.
    module = _generator()
    path = tmp_path / "s.pdf"
    module._build(path, footer=module.FOOTER, wrap_gap=8)
    second = ALPIAN_PDF_IMPORTER.parse(path.read_bytes()).accounts[0].rows[1]
    assert second.description == "Outgoing Local Payment: B. Example"


def test_a_currency_after_the_overview_stops_is_bad_file() -> None:
    # The Overview ends at the "Total" line, and the GBP balance after it would be lost.
    assert refusal(fixture("currency_after_subtotal.pdf")) == "bad_file"


def test_page_one_text_after_the_overview_is_still_allowed(tmp_path: Path) -> None:
    # Only a line shaped like an Overview row is refused, not any capitalised word.
    module = _generator()
    path = tmp_path / "s.pdf"
    module._build(
        path,
        overview_tail=(("Total", "", "", "", ""), ("BIC", "ALPICHGG"), ("TEL", "022 555 01 23")),
    )
    assert ALPIAN_PDF_IMPORTER.parse(path.read_bytes()) == ALPIAN_PDF_IMPORTER.parse(fixture())


def test_a_currency_with_blank_cells_after_the_overview_stops_is_bad_file(
    tmp_path: Path,
) -> None:
    module = _generator()
    path = tmp_path / "s.pdf"
    module._build(path, overview_tail=(("Total", "", "", "", ""), ("GBP", "5.00", "", "", "5.00")))
    assert refusal(path.read_bytes()) == "bad_file"


def test_the_account_key_is_the_iban_under_the_title() -> None:
    # The other IBAN comes first on the page and passes its checksum, so only the
    # title anchor tells them apart.
    accounts = ALPIAN_PDF_IMPORTER.parse(fixture("second_iban.pdf")).accounts
    assert [a.external_id for a in accounts] == [
        statement_account_id("alpian_pdf", f"{IBAN} {currency}") for currency in ("CHF", "USD")
    ]
    assert accounts[0].name.endswith("8009 CHF")


def test_an_iban_with_a_bad_checksum_is_bad_file() -> None:
    assert refusal(fixture("bad_iban.pdf")) == "bad_file"


def test_no_iban_under_the_title_is_bad_file(tmp_path: Path) -> None:
    # An IBAN elsewhere on the page doesn't stand in for the account's.
    module = _generator()
    path = tmp_path / "s.pdf"
    module._build(path, iban="", above_title=f"IBAN {IBAN}")
    assert refusal(path.read_bytes()) == "bad_file"


def test_negative_balances_import(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Overdrawn all month: the start, every running balance and the end are below zero.
    overview = [("CHF", "-100.00", "50.00", "30.00", "-80.00"), OVERVIEW[1], OVERVIEW[2]]
    rows = [
        (
            (
                "2026-10-05",
                "2026-10-05",
                "Incoming Payment",
                "A. Example",
                "0.00",
                "50.00",
                "-50.00",
            ),
            None,
        ),
        (
            ("2026-10-20", "2026-10-20", "Outgoing Local", "B. Example", "30.00", "0.00", "-80.00"),
            "Payment",
        ),
    ]
    chf = ALPIAN_PDF_IMPORTER.parse(generated(tmp_path, monkeypatch, overview, rows)).accounts[0]
    assert chf.currency == "CHF"
    assert [r.amount for r in chf.rows] == [5000, -3000]
    assert chf.closing == StatementBalance(date(2026, 10, 31), -8000, "CHF")


def test_a_negative_balance_read_as_positive_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The first running balance lost its minus sign; everything else adds up.
    overview = [("CHF", "-100.00", "50.00", "30.00", "-80.00"), OVERVIEW[1], OVERVIEW[2]]
    rows = [
        (
            (
                "2026-10-05",
                "2026-10-05",
                "Incoming Payment",
                "A. Example",
                "0.00",
                "50.00",
                "50.00",
            ),
            None,
        ),
        (
            ("2026-10-20", "2026-10-20", "Outgoing Local", "B. Example", "30.00", "0.00", "-80.00"),
            "Payment",
        ),
    ]
    assert refusal(generated(tmp_path, monkeypatch, overview, rows)) == "balance_mismatch"


def test_a_currency_with_activity_that_ends_at_zero_is_an_account(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    overview = [("CHF", "100.00", "50.00", "150.00", "0.00"), OVERVIEW[1], OVERVIEW[2]]
    rows = [
        ROWS[0],
        (
            ("2026-10-20", "2026-10-20", "Outgoing Local", "B. Example", "150.00", "0.00", "0.00"),
            "Payment",
        ),
    ]
    statement = ALPIAN_PDF_IMPORTER.parse(generated(tmp_path, monkeypatch, overview, rows))
    assert [a.currency for a in statement.accounts] == ["CHF", "USD"]
    chf = statement.accounts[0]
    assert [r.amount for r in chf.rows] == [5000, -15000]
    assert chf.closing == StatementBalance(date(2026, 10, 31), 0, "CHF")


@pytest.mark.parametrize("symbol", ["$", "£", "€"])
@pytest.mark.parametrize("cell", [_DEBIT := 4, _CREDIT := 5, _BALANCE := 6])
def test_a_currency_symbol_in_a_table_cell_is_bad_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, symbol: str, cell: int
) -> None:
    # A CHF cell printed as "$50.00" must not be read as fifty francs.
    values, wrapped = ROWS[1]
    marked = tuple(symbol + v if i == cell else v for i, v in enumerate(values))
    rows = [ROWS[0], (marked, wrapped)]
    assert refusal(generated(tmp_path, monkeypatch, OVERVIEW, rows)) == "bad_file"


@pytest.mark.parametrize("symbol", ["$", "£", "€"])
@pytest.mark.parametrize("cell", [1, 2, 3, 4])
def test_a_currency_symbol_in_an_overview_cell_is_bad_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, symbol: str, cell: int
) -> None:
    marked = tuple(symbol + v if i == cell else v for i, v in enumerate(OVERVIEW[0]))
    assert refusal(generated(tmp_path, monkeypatch, [marked, *OVERVIEW[1:]], ROWS)) == "bad_file"


def test_the_symbol_fixture_is_bad_file() -> None:
    assert refusal(fixture("symbol_amount.pdf")) == "bad_file"


@pytest.mark.parametrize(("cell", "printed"), [(4, "-30.00"), (5, "-50.00")])
def test_a_signed_debit_or_credit_cell_is_bad_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cell: int, printed: str
) -> None:
    # A sign inside a Debit or Credit column would flip the row's direction.
    rows = [
        (tuple(printed if i == cell and v != "0.00" else v for i, v in enumerate(values)), wrap)
        for values, wrap in ROWS
    ]
    assert refusal(generated(tmp_path, monkeypatch, OVERVIEW, rows)) == "bad_file"


def test_a_signed_overview_total_is_bad_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    overview = [("CHF", "100.00", "-50.00", "-70.00", "120.00"), OVERVIEW[1], OVERVIEW[2]]
    assert refusal(generated(tmp_path, monkeypatch, overview, ROWS)) == "bad_file"
