"""Swisscard credit card CSV exports (`,`-separated, UTF-8, every field quoted).

Excel re-saves the file with a BOM and CRLF line ends, and may add a `sep=` line, so those
are all read the same way. Pending rows have no amount in the card's currency, so they are
skipped and counted; one with no card number is counted under the file's first card, as
is everything a card with no row to keep rejected or skipped. A file whose rows are all
pending is refused as `only_pending`: it does name a card, so `no_accounts` would be wrong.
Amounts are mostly magnitudes but some carry a minus sign, so the direction comes from
`Debit/Credit` and the sign has to agree with it.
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

FORMAT = "swisscard_csv"

HEADERS = (
    "Transaction date",
    "Description",
    "Merchant",
    "Card number",
    "Currency",
    "Amount",
    "Foreign Currency",
    "Amount in foreign currency",
    "Debit/Credit",
    "Status",
    "Merchant Category",
    "Registered Category",
)
_DATE, _DESCRIPTION, _MERCHANT, _CARD, _CURRENCY, _AMOUNT = range(6)
_CARD_NUMBER = re.compile(r"[0-9][0-9* ]*", re.ASCII)
_FOREIGN_CURRENCY, _FOREIGN_AMOUNT, _DIRECTION, _STATUS = range(6, 10)


@dataclass(slots=True)
class _Account:
    currency: str = ""
    rows: list[StatementRow] = field(default_factory=list)
    rejected: list[Rejected] = field(default_factory=list)
    pending: int = 0


def _records(data: bytes) -> list[list[str]] | None:
    """The file's lines as cells, after the optional `sep=` line and the header. None
    when it isn't UTF-8 or the header isn't exactly the 12 known columns."""
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return None
    reader = csv.reader(io.StringIO(text, newline=""))
    try:
        first = next(reader)
        if first and first[0].strip().lower().startswith("sep="):
            first = next(reader)
        if tuple(cell.strip() for cell in first) != HEADERS:
            return None
        return list(reader)
    except (StopIteration, csv.Error):
        return None


def _row(cells: list[str], account: _Account) -> StatementRow:
    currency = parse_code(cells[_CURRENCY])
    if account.currency and currency != account.currency:
        raise Bad("bad_currency")
    try:
        direction = Direction(cells[_DIRECTION].strip().lower())
    except ValueError:
        raise Bad("bad_row") from None
    printed = parse_money(cells[_AMOUNT], currency)
    if (printed < 0) if direction is Direction.DEBIT else (printed > 0):
        raise Bad("amount_mismatch")
    amount = signed_amount(abs(printed), direction)
    original_amount = None
    original_currency = ""
    foreign = cells[_FOREIGN_CURRENCY].strip().upper()
    if foreign and foreign != currency:
        code = parse_code(foreign)
        original = abs(parse_money(cells[_FOREIGN_AMOUNT], code))
        original_amount, original_currency = card_original(amount, original, code, currency)
    description = " ".join(cells[_DESCRIPTION].split())
    return StatementRow(
        booked_on=parse_date(cells[_DATE], "%d.%m.%Y"),
        value_on=None,
        amount=amount,
        currency=currency,
        description=description,
        merchant_raw=" ".join(cells[_MERCHANT].split()) or description,
        external_id=None,
        original_amount=original_amount,
        original_currency=original_currency,
    )


class SwisscardCsvImporter:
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
        cardless_pending = 0
        index = 0
        for cells in records:
            if not any(cell.strip() for cell in cells):
                continue
            wide = len(cells) == len(HEADERS)
            number = cells[_CARD].strip() if len(cells) > _CARD else ""
            if wide and cells[_STATUS].strip().lower() == "pending":
                if number:  # skipped before anything else is checked
                    accounts.setdefault(number, _Account()).pending += 1
                else:
                    cardless_pending += 1
                index += 1
                continue
            if not number or (not wide and not _CARD_NUMBER.fullmatch(number)):
                # A shifted row's card cell may hold anything, so only a masked number
                # will do. Otherwise there's no card to file the row under.
                raise StatementError("bad_file")
            account = accounts.setdefault(number, _Account())
            try:
                if not wide:
                    raise Bad("bad_row")
                if cells[_STATUS].strip().lower() != "posted":
                    raise Bad("bad_row")
                row = _row(cells, account)
            except Bad as bad:
                account.rejected.append(Rejected(index, bad.reason))
            else:
                account.currency = account.currency or row.currency
                account.rows.append(row)
            finally:
                index += 1
        kept = [(number, account) for number, account in accounts.items() if account.rows]
        # A card with no row to keep isn't imported, so what it rejected and skipped is
        # counted under the first kept card, like a cardless pending row.
        dropped = [account for account in accounts.values() if not account.rows]
        rejected = [r for account in dropped for r in account.rejected]
        pending = cardless_pending + sum(account.pending for account in dropped)
        if not kept:
            if rejected:
                raise StatementError("no_valid_rows")
            raise StatementError("only_pending" if pending else "no_accounts")
        first = kept[0][1]
        first.rejected = sorted([*first.rejected, *rejected], key=lambda r: r.index)
        first.pending += pending
        return Statement(format=FORMAT, accounts=[self._account(*pair) for pair in kept])

    @staticmethod
    def _account(number: str, account: _Account) -> StatementAccount:
        booked = [row.booked_on for row in account.rows]
        return StatementAccount(
            external_id=statement_account_id(FORMAT, number),
            name="Card …" + number[-4:],
            currency=account.currency,
            type="card",
            since=min(booked),
            until=max(booked),
            rows=account.rows,
            rejected=account.rejected,
            closing=None,
            skipped={"pending_skipped": account.pending} if account.pending else {},
        )


SWISSCARD_CSV_IMPORTER = SwisscardCsvImporter()
