"""UBS credit card CSV exports (`;`-separated, usually ISO-8859-1).

The export may start with a `sep=;` hint line for Excel, and Excel re-saves it as UTF-8
with a BOM and CRLF line ends, so those are all read the same way. Below the rows come a
blank line, a `Total` line and a sums line. The sums don't match the rows' own, so they
are never used, and nothing after the first blank line is read.
"""

import csv
import io
import re
from dataclasses import dataclass, field
from datetime import date, datetime

from connections.domain.statements import (
    Rejected,
    Statement,
    StatementAccount,
    StatementError,
    StatementRow,
    card_original,
    parse_amount,
    statement_account_id,
)
from spending.money import currency_code

FORMAT = "ubs_card_csv"

HEADERS = (
    "Account number",
    "Card number",
    "Account/Cardholder",
    "Purchase date",
    "Booking text",
    "Sector",
    "Amount",
    "Original currency",
    "Rate",
    "Currency",
    "Debit",
    "Credit",
    "Booked",
)
_ACCOUNT, _PURCHASED, _TEXT, _AMOUNT, _ORIGINAL, _CURRENCY, _DEBIT, _CREDIT, _BOOKED = (
    HEADERS.index(name)
    for name in (
        "Account number",
        "Purchase date",
        "Booking text",
        "Amount",
        "Original currency",
        "Currency",
        "Debit",
        "Credit",
        "Booked",
    )
)
_ACCOUNT_NUMBER = re.compile(r"[0-9][0-9 ]*", re.ASCII)  # the `Total` lines never match


class _Bad(Exception):
    """Internal: one row can't be read. Carries the `Rejected` reason."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


@dataclass(slots=True)
class _Account:
    currency: str = ""
    rows: list[StatementRow] = field(default_factory=list)
    rejected: list[Rejected] = field(default_factory=list)


def _decode(data: bytes) -> str:
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data.decode("latin-1")


def _records(data: bytes) -> list[list[str]] | None:
    """The file's lines as cells, after the optional `sep=` line and the header. None
    when the header isn't exactly the 13 known columns."""
    reader = csv.reader(io.StringIO(_decode(data), newline=""), delimiter=";")
    try:
        first = next(reader)
        if first and first[0].strip().lower().startswith("sep="):
            first = next(reader)
    except (StopIteration, csv.Error):
        return None
    if tuple(cell.strip() for cell in first) != HEADERS:
        return None
    try:
        return list(reader)
    except csv.Error:
        return None


def _date(text: str) -> date:
    try:
        return datetime.strptime(text.strip(), "%d.%m.%Y").date()
    except ValueError:
        raise _Bad("bad_row") from None


def _amount(text: str, currency: str) -> int:
    try:
        return parse_amount(text, currency)
    except ValueError as error:
        raise _Bad("bad_precision" if "decimal places" in str(error) else "bad_row") from None


def _code(text: str) -> str:
    try:
        return currency_code(text.strip())
    except ValueError:
        raise _Bad("bad_currency") from None


def _row(cells: list[str], account: _Account) -> StatementRow:
    if len(cells) != len(HEADERS):
        raise _Bad("bad_row")
    currency = _code(cells[_CURRENCY])
    if account.currency and currency != account.currency:
        raise _Bad("bad_currency")
    debit, credit = cells[_DEBIT].strip(), cells[_CREDIT].strip()
    if debit and credit:
        raise _Bad("ambiguous_direction")
    if not debit and not credit:
        raise _Bad("bad_row")
    magnitude = _amount(debit or credit, currency)
    if magnitude < 0:
        raise _Bad("bad_row")
    amount = -magnitude if debit else magnitude
    original_amount, original_currency = None, ""
    foreign = cells[_ORIGINAL].strip().upper()
    if foreign and foreign != currency:
        code = _code(foreign)
        original = abs(_amount(cells[_AMOUNT], code))
        original_amount, original_currency = card_original(amount, original, code, currency)
    description = " ".join(cells[_TEXT].split())
    return StatementRow(
        booked_on=_date(cells[_BOOKED]),
        value_on=_date(cells[_PURCHASED]),
        amount=amount,
        currency=currency,
        description=description,
        merchant_raw=description,
        external_id=None,
        original_amount=original_amount,
        original_currency=original_currency,
    )


class UbsCardCsvImporter:
    format = FORMAT

    def detect(self, filename: str, head: bytes) -> bool:
        try:
            return _records(head) is not None
        except Exception:
            return False

    def parse(self, data: bytes) -> Statement:
        records = _records(data)
        if records is None:
            raise StatementError("bad_file")
        accounts: dict[str, _Account] = {}
        skipped = 0
        index = 0
        for cells in records:
            if not any(cell.strip() for cell in cells):
                break  # what follows is the `Total` line and the sums
            number = cells[_ACCOUNT].strip()
            if not _ACCOUNT_NUMBER.fullmatch(number):
                skipped += 1
                continue
            account = accounts.setdefault(number, _Account())
            try:
                row = _row(cells, account)
            except _Bad as bad:
                account.rejected.append(Rejected(index, bad.reason))
            else:
                account.currency = account.currency or row.currency
                account.rows.append(row)
            index += 1
        result = [
            self._account(number, account) for number, account in accounts.items() if account.rows
        ]
        if not result:
            raise StatementError("no_accounts")
        return Statement(format=FORMAT, accounts=result)

    @staticmethod
    def _account(number: str, account: _Account) -> StatementAccount:
        booked = [row.booked_on for row in account.rows]
        return StatementAccount(
            external_id=statement_account_id(FORMAT, number),
            name="Account …" + "".join(number.split())[-4:],
            currency=account.currency,
            type="card",
            since=min(booked),
            until=max(booked),
            rows=account.rows,
            rejected=account.rejected,
            closing=None,
            skipped={},
        )


UBS_CARD_CSV_IMPORTER = UbsCardCsvImporter()
