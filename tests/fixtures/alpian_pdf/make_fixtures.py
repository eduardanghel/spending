"""Generate the synthetic Alpian statements (uv run python this file)."""

import datetime as dt
import sys
from collections.abc import Sequence
from pathlib import Path

from fpdf import FPDF

IBAN = "CH5604835012345678009"
OTHER_IBAN = "GB82WEST12345698765432"  # a valid checksum, but not the account's
BAD_IBAN = "CH5604835012345678008"  # the account IBAN with its last digit changed
# Printed at the foot of the transactions page, across the Type and Narrative columns.
FOOTER = ("Alpian SA, Example Street 1, Geneva - Page 2 of 2", "Confidential")
# A subtotal line that isn't a currency, then a balance-only currency after it.
OVERVIEW_TAIL = (("Total", "", "", "", ""), ("GBP", "5.00", "0.00", "0.00", "5.00"))
OVERVIEW_HEADER = [
    (20, "Currency"),
    (50, "Start balance"),
    (85, "Credits"),
    (115, "Debits"),
    (145, "End balance"),
]
OVERVIEW_ROWS = [
    ("CHF", "100.00", "50.00", "30.00", "120.00"),
    ("EUR", "0.00", "0.00", "0.00", "0.00"),
    ("USD", "10.00", "0.00", "0.00", "10.00"),
]
TABLE_X = [15, 42, 69, 100, 140, 160, 182]
TABLE_HEADER = ["Booking date", "Value date", "Type", "Narrative", "Debit", "Credit", "Balance"]
# Each row: cells in column order, then the wrapped second line of the Type cell.
TABLE_ROWS = [
    (
        ("2026-10-05", "2026-10-05", "Incoming Payment", "A. Example", "0.00", "50.00", "150.00"),
        None,
    ),
    (
        ("2026-10-20", "2026-10-20", "Outgoing Local", "B. Example", "30.00", "0.00", "120.00"),
        "Payment",
    ),
]
# The first row with its credit printed after a currency symbol, in a CHF table.
SYMBOL_ROWS = [
    (
        ("2026-10-05", "2026-10-05", "Incoming Payment", "A. Example", "0.00", "$50.00", "150.00"),
        None,
    ),
    TABLE_ROWS[1],
]


def _build(
    path: Path,
    *,
    end_chf: str = "120.00",
    debit_header: str = "Debit",
    iban: str = IBAN,
    above_title: str | None = None,
    overview_tail: tuple[tuple[str, ...], ...] = (),
    footer: tuple[str, ...] = (),
    rows_per_page: int | None = None,
    first_row: int = 42,
    wrap_gap: int = 4,
    rows: Sequence[tuple[tuple[str, ...], str | None]] | None = None,
    encoding: str = "",
) -> None:
    table = TABLE_ROWS if rows is None else rows
    pdf = FPDF(unit="mm", format="A4")
    if encoding:  # "windows-1252" can draw a euro sign, the default latin-1 can't
        pdf.core_fonts_encoding = encoding
    pdf.set_creation_date(dt.datetime(2026, 11, 1, tzinfo=dt.UTC))
    pdf.set_compression(False)
    pdf.set_auto_page_break(False)

    pdf.add_page()
    if above_title:
        pdf.set_font("Helvetica", size=9)
        pdf.text(20, 15, above_title)
    pdf.set_font("Helvetica", "B", 16)
    pdf.text(20, 25, "Account Statement")
    pdf.set_font("Helvetica", size=9)
    pdf.text(20, 35, f"IBAN {iban}")
    pdf.text(20, 41, "from 2026-10-01 to 2026-10-31")
    pdf.set_font("Helvetica", "B", 12)
    pdf.text(20, 56, "Overview")
    pdf.set_font("Helvetica", "B", 9)
    for x, label in OVERVIEW_HEADER:
        pdf.text(x, 65, label)
    pdf.set_font("Helvetica", size=9)
    for i, row in enumerate(OVERVIEW_ROWS):
        cells = list(row)
        if cells[0] == "CHF":
            cells[4] = end_chf
        for (x, _), cell in zip(OVERVIEW_HEADER, cells, strict=True):
            pdf.text(x, 72 + 6 * i, cell)
    for i, tail in enumerate(overview_tail, start=len(OVERVIEW_ROWS)):
        for (x, _), cell in zip(OVERVIEW_HEADER, tail, strict=False):
            pdf.text(x, 72 + 6 * i, cell)

    # Each transactions page repeats the column header and carries the footer, if any.
    per_page = rows_per_page or len(table)
    header = [debit_header if h == "Debit" else h for h in TABLE_HEADER]
    for first in range(0, len(table), per_page):
        pdf.add_page()
        if first == 0:
            pdf.set_font("Helvetica", "B", 12)
            pdf.text(15, 25, "Account Transactions - CHF")
        pdf.set_font("Helvetica", "B", 8)
        for x, label in zip(TABLE_X, header, strict=True):
            pdf.text(x, 35, label)
        pdf.set_font("Helvetica", size=8)
        y = first_row
        for values, wrapped in table[first : first + per_page]:
            for x, cell in zip(TABLE_X, values, strict=True):
                pdf.text(x, y, cell)
            if wrapped:
                pdf.text(TABLE_X[2], y + wrap_gap, wrapped)
                y += wrap_gap
            y += 6
        for i, line in enumerate(footer):
            pdf.text(TABLE_X[2], 284 + 4 * i, line)
    pdf.output(str(path))


def make(out_dir: Path | None = None) -> None:
    out = out_dir or Path(__file__).parent
    out.mkdir(parents=True, exist_ok=True)
    _build(out / "statement.pdf")
    _build(out / "bad_total.pdf", end_chf="121.00")
    _build(out / "changed_header.pdf", debit_header="Amount")
    _build(out / "footer.pdf", footer=FOOTER)
    _build(out / "currency_after_subtotal.pdf", overview_tail=OVERVIEW_TAIL)
    _build(out / "second_iban.pdf", above_title=f"Correspondent IBAN {OTHER_IBAN}")
    _build(out / "bad_iban.pdf", iban=BAD_IBAN)
    _build(out / "symbol_amount.pdf", rows=SYMBOL_ROWS)


if __name__ == "__main__":
    make(Path(sys.argv[1]) if len(sys.argv) > 1 else None)
