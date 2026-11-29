"""Generate the synthetic Robinhood statements (uv run python this file)."""

import datetime as dt
import sys
from pathlib import Path

from fpdf import FPDF

LABEL_X = 20
OPENING_X = 110
CLOSING_X = 150
ROWS = [
    ("Brokerage Cash Balance", "$150.00", "$200.00"),
    ("Deposit Sweep Balance", "$30.00", "$34.56"),
    ("Total Securities", "$900.00", "$1,000.00"),
    ("Portfolio Value", "$1,080.00", "$1,234.56"),
]


def _build(path: Path, *, portfolio_closing: str = "$1,234.56") -> None:
    pdf = FPDF(unit="mm", format="A4")
    pdf.set_creation_date(dt.datetime(2026, 11, 1, tzinfo=dt.UTC))
    pdf.set_compression(False)
    pdf.set_auto_page_break(False)

    pdf.add_page()
    pdf.set_font("Helvetica", "B", 16)
    pdf.text(20, 25, "Account Summary")
    pdf.set_font("Helvetica", size=9)
    pdf.text(20, 35, "01/10/2026 to 31/10/2026")
    pdf.text(20, 41, "Account ********0003")
    pdf.set_font("Helvetica", "B", 9)
    pdf.text(OPENING_X, 55, "Opening")
    pdf.text(CLOSING_X, 55, "Closing")
    pdf.set_font("Helvetica", size=9)
    for i, (label, opening, closing) in enumerate(ROWS):
        if label == "Portfolio Value":
            closing = portfolio_closing
        y = 62 + 6 * i
        pdf.text(LABEL_X, y, label)
        pdf.text(OPENING_X, y, opening)
        pdf.text(CLOSING_X, y, closing)

    pdf.add_page()
    pdf.set_font("Helvetica", "B", 16)
    pdf.text(20, 25, "Account Activity")
    pdf.output(str(path))


def make(out_dir: Path | None = None) -> None:
    out = out_dir or Path(__file__).parent
    out.mkdir(parents=True, exist_ok=True)
    _build(out / "statement.pdf")
    _build(out / "bad_total.pdf", portfolio_closing="$1,234.57")


if __name__ == "__main__":
    make(Path(sys.argv[1]) if len(sys.argv) > 1 else None)
