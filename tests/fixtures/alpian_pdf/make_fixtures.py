"""Generate the synthetic Alpian statements (uv run python this file)."""

import datetime as dt
import sys
from pathlib import Path

from fpdf import FPDF

IBAN = "CH5604835012345678009"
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


def _build(path: Path, *, end_chf: str = "120.00", debit_header: str = "Debit") -> None:
    pdf = FPDF(unit="mm", format="A4")
    pdf.set_creation_date(dt.datetime(2026, 11, 1, tzinfo=dt.UTC))
    pdf.set_compression(False)
    pdf.set_auto_page_break(False)

    pdf.add_page()
    pdf.set_font("Helvetica", "B", 16)
    pdf.text(20, 25, "Account Statement")
    pdf.set_font("Helvetica", size=9)
    pdf.text(20, 35, f"IBAN {IBAN}")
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

    pdf.add_page()
    pdf.set_font("Helvetica", "B", 12)
    pdf.text(15, 25, "Account Transactions - CHF")
    pdf.set_font("Helvetica", "B", 8)
    header = [debit_header if h == "Debit" else h for h in TABLE_HEADER]
    for x, label in zip(TABLE_X, header, strict=True):
        pdf.text(x, 35, label)
    pdf.set_font("Helvetica", size=8)
    y = 42
    for values, wrapped in TABLE_ROWS:
        for x, cell in zip(TABLE_X, values, strict=True):
            pdf.text(x, y, cell)
        if wrapped:
            pdf.text(TABLE_X[2], y + 4, wrapped)
            y += 4
        y += 6
    pdf.output(str(path))


def make(out_dir: Path | None = None) -> None:
    out = out_dir or Path(__file__).parent
    out.mkdir(parents=True, exist_ok=True)
    _build(out / "statement.pdf")
    _build(out / "bad_total.pdf", end_chf="121.00")
    _build(out / "changed_header.pdf", debit_header="Amount")


if __name__ == "__main__":
    make(Path(sys.argv[1]) if len(sys.argv) > 1 else None)
