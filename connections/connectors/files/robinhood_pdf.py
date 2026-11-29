"""Robinhood PDF statements, read from page 1's word positions with `pdfplumber`.

Page 1 has the period (`dd/mm/yyyy to dd/mm/yyyy`, day first), the masked account number
and an Account Summary: four lines with an Opening and a Closing column. The activity
tables aren't read (their layout isn't known), so no rows are produced. Lines under an
"Account Activity" heading are only counted, as `activity_ignored`, and never become money.

Amounts carry a dollar sign, after the minus of a negative one (`-$1,234.56`, a margin
debit, say). The summary must add up in both columns: Brokerage Cash + Deposit Sweep +
Total Securities = Portfolio Value. The closing Portfolio Value is the account's balance on
the period's last day.
"""

import io
import re
from datetime import date, datetime
from decimal import Decimal
from typing import Any

import pdfplumber

from connections.domain.statements import (
    Statement,
    StatementAccount,
    StatementBalance,
    StatementError,
    check_sum,
    parse_symbol_amount,
    statement_account_id,
)

FORMAT = "robinhood_pdf"
MAX_PAGES = 20
CURRENCY = "USD"
SYMBOL = "$"

TITLE = "Account Summary"
VALUE_LABEL = "Portfolio Value"
PARTS = ("Brokerage Cash Balance", "Deposit Sweep Balance", "Total Securities")
ACTIVITY = "Account Activity"

_PERIOD = re.compile(r"([0-9]{2}/[0-9]{2}/[0-9]{4}) to ([0-9]{2}/[0-9]{2}/[0-9]{4})")
_ACCOUNT = re.compile(r"Account (\*+[0-9]+)")
_LINE_TOLERANCE = 20  # tenths of a point: words on one printed line differ in `top` by less
_COLUMN_TOLERANCE = 10  # tenths of a point: a value may start this far left of its header

Line = list[tuple[str, int]]  # (text, x0 in tenths of a point), left to right


class _Bad(Exception):
    """Internal: the layout isn't the one this module knows. Becomes `bad_file`."""


class _Mismatch(Exception):
    """Internal: the numbers don't add up. Becomes `balance_mismatch`."""


def _tenths(position: Any) -> int:
    return round(Decimal(str(position)) * 10)


def _lines(page: Any) -> list[Line]:
    words = sorted(
        ((w["text"], _tenths(w["x0"]), _tenths(w["top"])) for w in page.extract_words()),
        key=lambda w: (w[2], w[1]),
    )
    grouped: list[tuple[int, Line]] = []
    for text, x0, top in words:
        if grouped and top - grouped[-1][0] < _LINE_TOLERANCE:
            grouped[-1][1].append((text, x0))
        else:
            grouped.append((top, [(text, x0)]))
    return [sorted(line, key=lambda w: w[1]) for _, line in grouped]


def _text(line: Line) -> str:
    return " ".join(text for text, _ in line)


def _is_statement(first: list[Line]) -> bool:
    texts = [_text(line) for line in first]
    return any(t.startswith(TITLE) for t in texts) and any(t.startswith(VALUE_LABEL) for t in texts)


def _date(text: str) -> date:
    try:
        return datetime.strptime(text, "%d/%m/%Y").date()
    except ValueError:
        raise _Bad from None


def _only(items: list[Any]) -> Any:
    if len(items) != 1:
        raise _Bad
    return items[0]


def _columns(first: list[Line]) -> tuple[int, int]:
    """The x0 of the Opening and Closing headers, which sit alone on one line."""
    line = _only([line for line in first if [t for t, _ in line] == ["Opening", "Closing"]])
    return line[0][1], line[1][1]


def _summary(first: list[Line], label: str, columns: tuple[int, int]) -> tuple[int, int]:
    """One summary line's (opening, closing) amounts, in minor units."""
    size = len(label.split())
    line = _only([line for line in first if _text(line[:size]) == label])
    cells: list[list[str]] = [[], []]
    for text, x0 in line[size:]:
        if x0 + _COLUMN_TOLERANCE >= columns[1]:
            cells[1].append(text)
        elif x0 + _COLUMN_TOLERANCE >= columns[0]:
            cells[0].append(text)
        else:
            raise _Bad
    try:
        # The dollar sign is required, so a pound or euro statement isn't read as dollars.
        opening, closing = (parse_symbol_amount("".join(c), SYMBOL, CURRENCY) for c in cells)
    except ValueError:
        raise _Bad from None
    return opening, closing


def _activity_rows(pages: list[list[Line]]) -> int:
    """How many lines follow an "Account Activity" heading. A count, never money."""
    count = 0
    under_heading = False
    for lines in pages:
        for line in lines:
            if _text(line) == ACTIVITY:
                under_heading = True
            elif under_heading:
                count += 1
    return count


def _read(pdf: Any) -> Statement:
    pages = [_lines(page) for page in pdf.pages]
    first = pages[0]
    if not _is_statement(first):
        raise _Bad
    texts = [_text(line) for line in first]
    period = _only([m for t in texts if (m := _PERIOD.fullmatch(t))])
    since, until = _date(period.group(1)), _date(period.group(2))
    if since > until:
        raise _Bad
    identifier = _only([m for t in texts if (m := _ACCOUNT.fullmatch(t))]).group(1)
    columns = _columns(first)
    value = _summary(first, VALUE_LABEL, columns)
    parts = [_summary(first, label, columns) for label in PARTS]
    for column in (0, 1):
        if not check_sum([part[column] for part in parts], value[column]):
            raise _Mismatch
    account = StatementAccount(
        external_id=statement_account_id(FORMAT, identifier),
        name=f"Account …{identifier[-4:]}",
        currency=CURRENCY,
        type="broker",
        since=since,
        until=until,
        rows=[],
        rejected=[],
        closing=StatementBalance(until, value[1], CURRENCY),
        skipped={"activity_ignored": _activity_rows(pages)},
    )
    return Statement(format=FORMAT, accounts=[account])


class RobinhoodPdfImporter:
    format = FORMAT

    def detect(self, filename: str, head: bytes) -> bool:
        if not head.startswith(b"%PDF"):
            return False
        try:
            with pdfplumber.open(io.BytesIO(head)) as pdf:
                return bool(pdf.pages) and _is_statement(_lines(pdf.pages[0]))
        except Exception:
            return False

    def parse(self, data: bytes) -> Statement:
        if not data.startswith(b"%PDF"):
            raise StatementError("bad_file")
        try:
            with pdfplumber.open(io.BytesIO(data)) as pdf:
                if len(pdf.pages) > MAX_PAGES:
                    raise StatementError("too_large")
                if not pdf.pages:
                    raise _Bad
                return _read(pdf)
        except StatementError:
            raise
        except _Mismatch:
            raise StatementError("balance_mismatch") from None
        except Exception:
            raise StatementError("bad_file") from None


ROBINHOOD_PDF_IMPORTER = RobinhoodPdfImporter()
