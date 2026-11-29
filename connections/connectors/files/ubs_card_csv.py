"""UBS credit card CSV exports (`;`-separated, usually ISO-8859-1).

The export may start with a `sep=;` hint line for Excel, and Excel re-saves it as UTF-8
with a BOM and CRLF line ends, so those are all read the same way. Below the rows come a
blank line, a `Total` line and a sums line. The sums don't match the rows' own, so they
are never used, and nothing after the first blank line or the `Total` line is read.

A row whose account number isn't one can't be filed under its own account, so it is
rejected as `bad_row` under the file's first account, where it is still counted. So are
the rejections of an account that has no row to keep, since that account isn't imported.
"""

import csv
import io
import re
from dataclasses import dataclass, field

from connections.connectors.files.csv_support import Bad, parse_code, parse_date, parse_money
from connections.domain.statements import (
    Direction,
    Rejected,
    Statement,
    StatementAccount,
    StatementError,
    StatementRow,
    card_original,
    signed_amount,
    statement_account_id,
)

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
_ACCOUNT_NUMBER = re.compile(r"[0-9][0-9 ]*", re.ASCII)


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


def _row(cells: list[str], account: _Account) -> StatementRow:
    if len(cells) != len(HEADERS):
        raise Bad("bad_row")
    currency = parse_code(cells[_CURRENCY])
    if account.currency and currency != account.currency:
        raise Bad("bad_currency")
    debit, credit = cells[_DEBIT].strip(), cells[_CREDIT].strip()
    if debit and credit:
        raise Bad("ambiguous_direction")
    if not debit and not credit:
        raise Bad("bad_row")
    magnitude = parse_money(debit or credit, currency)
    if magnitude < 0:
        raise Bad("bad_row")
    amount = signed_amount(magnitude, Direction.DEBIT if debit else Direction.CREDIT)
    original_amount, original_currency = None, ""
    foreign = cells[_ORIGINAL].strip().upper()
    if foreign and foreign != currency:
        code = parse_code(foreign)
        original = abs(parse_money(cells[_AMOUNT], code))
        original_amount, original_currency = card_original(amount, original, code, currency)
    description = " ".join(cells[_TEXT].split())
    return StatementRow(
        booked_on=parse_date(cells[_BOOKED], "%d.%m.%Y"),
        value_on=parse_date(cells[_PURCHASED], "%d.%m.%Y"),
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
        unfiled: list[Rejected] = []  # rows with no account number to file them under
        for index, cells in enumerate(records):
            if not any(cell.strip() for cell in cells):
                break  # what follows is the `Total` line and the sums
            number = cells[_ACCOUNT].strip()
            if number.casefold().startswith("total"):
                break  # the same, when the blank line before it is missing
            if not _ACCOUNT_NUMBER.fullmatch(number):
                unfiled.append(Rejected(index, "bad_row"))
                continue
            account = accounts.setdefault(number, _Account())
            try:
                row = _row(cells, account)
            except Bad as bad:
                account.rejected.append(Rejected(index, bad.reason))
            else:
                account.currency = account.currency or row.currency
                account.rows.append(row)
        kept = [(number, account) for number, account in accounts.items() if account.rows]
        # An account with no row to keep isn't imported, so its rejections go with the
        # unfiled ones, so every rejected row is counted and the connection is not marked ok.
        unfiled += [
            r for account in accounts.values() if not account.rows for r in account.rejected
        ]
        if not kept:
            raise StatementError("no_valid_rows" if unfiled else "no_accounts")
        first = kept[0][1]
        first.rejected = sorted([*first.rejected, *unfiled], key=lambda r: r.index)
        return Statement(format=FORMAT, accounts=[self._account(*pair) for pair in kept])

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
