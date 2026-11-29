"""Alpian PDF account statements, read from word positions with `pdfplumber`.

One statement covers one IBAN with a sub-account per currency. Page 1 has the period and
an Overview table (start balance, credits, debits and end balance per currency). Each
currency with activity then has an "Account Transactions - <CCY>" table whose rows carry
a running balance. The `Type` cell wraps onto a second line, and the table finder merges
wrapped cells, so rows are rebuilt from words: grouped into lines by their `top` and into
columns by the header words' `x0` (values are left-aligned under their headers).

Every number is checked before anything is returned: the Overview must add up, the rows
must sum to its credits and debits, and each running balance must follow from the last.
"""

import io
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from typing import Any

import pdfplumber

from connections.domain.iban import iban_is_valid
from connections.domain.statements import (
    Rejected,
    Statement,
    StatementAccount,
    StatementBalance,
    StatementError,
    StatementRow,
    check_running_balances,
    check_running_total,
    check_sum,
    debit_credit_amount,
    debit_credit_direction,
    parse_amount,
    statement_account_id,
)
from spending.money import currency_code

FORMAT = "alpian_pdf"
MAX_PAGES = 20

TITLE = "Account Statement"
OVERVIEW = "Overview"
OVERVIEW_HEADERS = ("Currency", "Start balance", "Credits", "Debits", "End balance")
TABLE_HEADERS = ("Booking date", "Value date", "Type", "Narrative", "Debit", "Credit", "Balance")
_BOOKED, _VALUE, _TYPE, _NARRATIVE, _DEBIT, _CREDIT, _BALANCE = range(len(TABLE_HEADERS))
_WRAPPED = frozenset({_TYPE, _NARRATIVE})  # the only cells that continue on the next line

_IBAN = re.compile(r"\b[A-Z]{2}[0-9]{2}[A-Z0-9]{11,30}\b", re.ASCII)
_PERIOD = re.compile(r"\bfrom ([0-9]{4}-[0-9]{2}-[0-9]{2}) to ([0-9]{4}-[0-9]{2}-[0-9]{2})\b")
_SECTION = re.compile(r"Account Transactions - ([A-Z]{3})", re.ASCII)
# Three capitals and nothing after them but amounts: an Overview row read as text, even
# one with blank cells. `_overview_shaped` also checks the capitals are a currency.
_OVERVIEW_ROW = re.compile(r"[A-Z]{3}(?: [-+]?[0-9][0-9,.']*)+", re.ASCII)
_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", re.ASCII)
_LINE_TOLERANCE = 20  # tenths of a point: words on one printed line differ in `top` by less
_COLUMN_TOLERANCE = 10  # tenths of a point: a value may start this far left of its header
# Tenths of a point (18 mm): an undated line whose top is this close to the bottom of the
# page is its footer. A wrapped cell can sit any distance below its row, even on the next
# page, so distance alone can't tell the two apart.
_FOOTER_BAND = 510


class _Bad(Exception):
    """Internal: the layout isn't the one this module knows. Becomes `bad_file`."""


class _Mismatch(Exception):
    """Internal: the numbers don't add up. Becomes `balance_mismatch`."""


@dataclass(frozen=True, slots=True)
class _Word:
    text: str
    x0: int  # tenths of a point, so no float leaves pdfplumber
    top: int


Line = list[_Word]


@dataclass(slots=True)
class _Totals:
    start: int
    credits: int
    debits: int
    end: int


@dataclass(slots=True)
class _Table:
    """One currency's rows, cells already split into the seven columns."""

    lines: list[list[str]] = field(default_factory=list)


def _tenths(position: Any) -> int:
    return round(Decimal(str(position)) * 10)


def _lines(page: Any) -> list[Line]:
    words = sorted(
        (_Word(w["text"], _tenths(w["x0"]), _tenths(w["top"])) for w in page.extract_words()),
        key=lambda w: (w.top, w.x0),
    )
    lines: list[Line] = []
    for word in words:
        if lines and word.top - lines[-1][0].top < _LINE_TOLERANCE:
            lines[-1].append(word)
        else:
            lines.append([word])
    return [sorted(line, key=lambda w: w.x0) for line in lines]


def _text(line: Line) -> str:
    return " ".join(word.text for word in line)


def _columns(line: Line, headers: Sequence[str]) -> list[int] | None:
    """Each header's x0 when the line is exactly these headers in order, else None."""
    starts: list[int] = []
    position = 0
    for header in headers:
        size = len(header.split())
        words = line[position : position + size]
        if _text(words) != header:
            return None
        starts.append(words[0].x0)
        position += size
    return starts if position == len(line) else None


def _cells(line: Line, starts: Sequence[int]) -> list[str]:
    """The line's words split into columns. A word left of the first column is `_Bad`."""
    cells: list[list[str]] = [[] for _ in starts]
    for word in line:
        column = -1
        for i, start in enumerate(starts):
            if word.x0 + _COLUMN_TOLERANCE >= start:
                column = i
        if column < 0:
            raise _Bad
        cells[column].append(word.text)
    return [" ".join(cell) for cell in cells]


def _money(text: str, currency: str) -> int:
    """An amount in the table's own currency, which may carry a sign. A currency symbol
    is `_Bad`: "$50.00" in a CHF column must not be read as francs."""
    try:
        return parse_amount(text, currency, symbols=False)
    except ValueError:
        raise _Bad from None


def _date(text: str) -> date:
    try:
        return datetime.strptime(text, "%Y-%m-%d").date()
    except ValueError:
        raise _Bad from None


def _is_statement(first: list[Line]) -> bool:
    texts = [_text(line) for line in first]
    return (
        TITLE in texts
        and any(_IBAN.search(text) for text in texts)
        and OVERVIEW in texts
        and any(_columns(line, OVERVIEW_HEADERS) is not None for line in first)
    )


def _account_iban(first: list[Line]) -> str:
    """The IBAN on the line under the title: the only one there, with a valid checksum.
    Page 1 may carry other IBANs (a beneficiary's, say), which must not key the account."""
    texts = [_text(line) for line in first]
    below = texts.index(TITLE) + 1  # `_is_statement` checked the title is there
    ibans = _IBAN.findall(texts[below]) if below < len(texts) else []
    if len(ibans) != 1 or not iban_is_valid(ibans[0]):
        raise _Bad
    return str(ibans[0])


def _header(first: list[Line]) -> tuple[str, date, date]:
    """The IBAN and the period from page 1."""
    period = _PERIOD.search("\n".join(_text(line) for line in first))
    if period is None:
        raise _Bad
    since, until = _date(period.group(1)), _date(period.group(2))
    if since > until:
        raise _Bad
    return _account_iban(first), since, until


def _overview_shaped(line: Line) -> bool:
    """A currency code followed only by amounts, as an Overview row reads."""
    if not _OVERVIEW_ROW.fullmatch(_text(line)):
        return False
    try:
        currency_code(line[0].text)
    except ValueError:
        return False  # "TEL 022 555 01 23", say
    return True


def _overview(first: list[Line]) -> dict[str, _Totals]:
    """The Overview rows: the lines after its header that start with a currency code, up
    to the first one that doesn't. A line shaped like a row further down page 1 is `_Bad`,
    since its balance would otherwise be dropped without a word."""
    found = [(i, _columns(line, OVERVIEW_HEADERS)) for i, line in enumerate(first)]
    headers = [(i, starts) for i, starts in found if starts is not None]
    if len(headers) != 1:
        raise _Bad
    [(position, starts)] = headers
    totals: dict[str, _Totals] = {}
    rest = first[position + 1 :]
    for count, line in enumerate(rest):
        if not re.fullmatch(r"[A-Z]{3}", line[0].text, re.ASCII):
            if any(_overview_shaped(later) for later in rest[count:]):
                raise _Bad  # a currency after a subtotal line would lose its balance
            break
        cells = _cells(line, starts)
        try:
            currency = currency_code(cells[0])
        except ValueError:
            raise _Bad from None
        if currency in totals or not all(cells):
            raise _Bad
        start, credits, debits, end = (_money(cell, currency) for cell in cells[1:5])
        try:
            debit_credit_amount(debits, credits)  # signed totals would flip a direction
        except ValueError:
            raise _Bad from None
        totals[currency] = _Totals(start, credits, debits, end)
    if not totals:
        raise _Bad
    return totals


def _tables(pages: list[list[Line]], footers: list[int]) -> dict[str, _Table]:
    """Each currency's transaction lines, split into columns. A table may run over several
    pages, each repeating the column header. Lines outside a table are ignored, and so are
    undated lines at or below each page's `footers` mark."""
    tables: dict[str, _Table] = {}
    table: _Table | None = None
    for lines, footer in zip(pages, footers, strict=True):
        starts: list[int] | None = None  # each page repeats the header
        expect_header = False
        for line in lines:
            section = _SECTION.fullmatch(_text(line))
            if section:
                table = tables.setdefault(section.group(1), _Table())
                starts, expect_header = None, True
                continue
            columns = _columns(line, TABLE_HEADERS)
            if expect_header and columns is None:
                raise _Bad  # a renamed or missing column
            if columns is not None:
                if table is None:
                    raise _Bad
                starts, expect_header = columns, False
                continue
            if line[0].top >= footer and not _DATE.fullmatch(line[0].text):
                continue  # the page footer, which would read as a wrapped cell
            if table is not None and starts is not None:
                table.lines.append(_cells(line, starts))
        if expect_header:
            raise _Bad
    return tables


@dataclass(slots=True)
class _Account:
    rows: list[StatementRow] = field(default_factory=list)
    rejected: list[Rejected] = field(default_factory=list)


def _rows(table: _Table, currency: str, totals: _Totals) -> _Account:
    """Rows joined from their wrapped lines, checked against the running balance and the
    Overview's totals. A row with no clear direction is rejected, but still checked."""
    joined: list[list[str]] = []
    for cells in table.lines:
        if cells[_BOOKED]:
            joined.append(cells)
        elif joined and all(not cell for i, cell in enumerate(cells) if i not in _WRAPPED):
            for i in _WRAPPED:
                joined[-1][i] = " ".join(filter(None, (joined[-1][i], cells[i])))
        else:
            raise _Bad
    account = _Account()
    amounts: list[int] = []
    balances: list[int] = []
    credits: list[int] = []
    debits: list[int] = []
    for index, cells in enumerate(joined):
        if not _DATE.fullmatch(cells[_BOOKED]) or not cells[_BALANCE]:
            raise _Bad
        booked = _date(cells[_BOOKED])
        value = _date(cells[_VALUE]) if cells[_VALUE] else None
        debit, credit = _money(cells[_DEBIT], currency), _money(cells[_CREDIT], currency)
        try:
            amount = debit_credit_amount(debit, credit)
            direction = debit_credit_direction(debit, credit)
        except ValueError:
            raise _Bad from None
        amounts.append(amount)
        balances.append(_money(cells[_BALANCE], currency))
        credits.append(credit)
        debits.append(debit)
        if direction is None:
            account.rejected.append(Rejected(index, "ambiguous_direction"))
            continue
        kind, narrative = cells[_TYPE], cells[_NARRATIVE]
        account.rows.append(
            StatementRow(
                booked_on=booked,
                value_on=value,
                amount=amount,
                currency=currency,
                description=f"{kind}: {narrative}" if kind and narrative else kind or narrative,
                merchant_raw=narrative,
                external_id=None,
            )
        )
    if not (
        check_running_balances(totals.start, amounts, balances)
        and check_sum(credits, totals.credits)
        and check_sum(debits, totals.debits)
        and check_running_total(totals.start, amounts, totals.end)
    ):
        raise _Mismatch
    return account


def _read(pdf: Any) -> Statement:
    pages = [_lines(page) for page in pdf.pages]
    footers = [_tenths(page.height) - _FOOTER_BAND for page in pdf.pages]
    first = pages[0]
    if not _is_statement(first):
        raise _Bad
    iban, since, until = _header(first)
    overview = _overview(first)
    tables = _tables(pages, footers)
    if not set(tables) <= set(overview):
        raise _Bad  # a currency with rows but no Overview line
    accounts: list[StatementAccount] = []
    for currency, totals in overview.items():
        movement = debit_credit_amount(totals.debits, totals.credits)
        if not check_running_total(totals.start, [movement], totals.end):
            raise _Mismatch
        table = tables.get(currency, _Table())
        account = _rows(table, currency, totals)
        if not table.lines and totals == _Totals(0, 0, 0, 0):
            continue
        accounts.append(
            StatementAccount(
                external_id=statement_account_id(FORMAT, f"{iban} {currency}"),
                name=f"Account …{iban[-4:]} {currency}",
                currency=currency,
                type="current",
                since=since,
                until=until,
                rows=account.rows,
                rejected=account.rejected,
                closing=StatementBalance(until, totals.end, currency),
                skipped={},
            )
        )
    if not accounts:
        raise StatementError("no_accounts")
    return Statement(format=FORMAT, accounts=accounts)


class AlpianPdfImporter:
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


ALPIAN_PDF_IMPORTER = AlpianPdfImporter()
