"""Parsed bank statements as pure data. No Django, no network, no provider names."""

import hashlib
import re
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from enum import StrEnum

from spending.errors import SafeError
from spending.money import minor_units


@dataclass(frozen=True, slots=True)
class Rejected:
    """A row that couldn't be imported.

    `index` is the row's 0-based position among the file's data rows, in file order.
    Skipped, pending and rejected rows all take a position. Headers, blank lines and
    summary lines don't.
    """

    index: int
    reason: str  # ambiguous_direction | amount_mismatch | bad_currency | bad_precision | bad_row


@dataclass(frozen=True, slots=True)
class StatementRow:
    booked_on: date
    value_on: date | None
    amount: int  # minor units, negative is money out
    currency: str
    description: str
    merchant_raw: str
    external_id: str | None  # the bank's own reference, else None
    flow_hint: str = ""  # "" or a FlowHint value
    original_amount: int | None = None
    original_currency: str = ""
    # The bank's reference, even when another row of the file shares it and so
    # `external_id` is None. Normalise keys such rows against the stored ones.
    reference: str = ""


@dataclass(frozen=True, slots=True)
class StatementBalance:
    as_of: date
    amount: int
    currency: str


@dataclass(frozen=True, slots=True)
class StatementAccount:
    external_id: str  # statement_account_id(...)
    name: str
    currency: str
    type: str  # an Account.Type value
    since: date
    until: date
    rows: list[StatementRow]
    rejected: list[Rejected]
    closing: StatementBalance | None
    skipped: Mapping[str, int]  # pending_skipped, activity_ignored, ...


@dataclass(frozen=True, slots=True)
class Statement:
    format: str
    accounts: list[StatementAccount]


class StatementError(SafeError):
    """A file was refused. The code is one of: unknown_format, ambiguous_format, too_large,
    bad_file, balance_mismatch, no_accounts, no_valid_rows, only_pending, unknown_account,
    account_conflict.

    `no_valid_rows` is a file that has rows, at least one of them rejected, and none that
    import. `only_pending` is a file whose rows are all still pending, none rejected.
    `no_accounts` is a file with nothing to import and nothing rejected or pending either.

    An `account_conflict` also carries the reason the file can't go where it was sent:
    other_connection, two_homes, no_connection, not_file, revoked, name_taken or
    name_too_long. Other codes have no reason.
    """

    def __init__(self, code: str, reason: str = "") -> None:
        self.code = code
        self.reason = reason
        super().__init__(f"{code} ({reason})" if reason else code)


def statement_account_id(family: str, identifier: str) -> str:
    """A stable `Account.external_id`. Hashed, because ingest and normalise log these ids."""
    digest = hashlib.sha256(f"{family}\0{identifier}".encode()).hexdigest()
    return "f-" + digest[:32]


def normalise_description(description: str) -> str:
    """The description form shared by `dedupe_hash` and `occurrences`."""
    return " ".join(description.casefold().split())


def occurrences(rows: Sequence[StatementRow]) -> list[int]:
    """Each row's 0-based position among rows with the same date, amount, currency and
    normalised description, in file order. Feeds `dedupe_hash(occurrence=...)`."""
    seen: Counter[tuple[date, int, str, str]] = Counter()
    result: list[int] = []
    for row in rows:
        key = (row.booked_on, row.amount, row.currency, normalise_description(row.description))
        result.append(seen[key])
        seen[key] += 1
    return result


def card_original(
    amount: int, magnitude: int, currency: str, row_currency: str
) -> tuple[int | None, str]:
    """A card row's own purchase amount, signed like the row, and its currency.

    `(None, "")` when it adds nothing: the currency is the row's own, or either side is
    zero. A zero on one side can't carry a sign, and the database refuses a mismatch.
    """
    if not currency or currency == row_currency or amount == 0 or magnitude == 0:
        return None, ""
    return (magnitude if amount > 0 else -magnitude), currency


class Direction(StrEnum):
    CREDIT = "credit"  # money in
    DEBIT = "debit"  # money out


# MT940 `:61:` and balance marks. A reversal undoes the opposite direction.
_MT940_DIRECTIONS = {
    "C": Direction.CREDIT,
    "RD": Direction.CREDIT,
    "D": Direction.DEBIT,
    "RC": Direction.DEBIT,
}


def mt940_direction(status: object) -> Direction:
    """The direction of an MT940 debit/credit mark. Raises `ValueError` for any other."""
    direction = _MT940_DIRECTIONS.get(status) if isinstance(status, str) else None
    if direction is None:
        raise ValueError("not an MT940 debit/credit mark")
    return direction


def signed_amount(magnitude: int, direction: Direction) -> int:
    """A magnitude in minor units, signed so money out is negative. Raises `ValueError`
    for a negative magnitude, which would otherwise flip the direction."""
    if magnitude < 0:
        raise ValueError("a magnitude can't be negative")
    return -magnitude if direction is Direction.DEBIT else magnitude


def debit_credit_amount(debit: int, credit: int) -> int:
    """The signed amount of a row printed with separate Debit and Credit cells, in minor
    units: credit less debit. Raises `ValueError` for a negative cell, whose sign would
    otherwise flip the row's direction."""
    return signed_amount(credit, Direction.CREDIT) + signed_amount(debit, Direction.DEBIT)


def debit_credit_direction(debit: int, credit: int) -> Direction | None:
    """Which way a Debit and Credit row moves money. None when both cells or neither are
    set, since the row's direction is then unclear. Raises `ValueError` like
    `debit_credit_amount`."""
    debit_credit_amount(debit, credit)
    if (debit == 0) == (credit == 0):
        return None
    return Direction.CREDIT if credit else Direction.DEBIT


def check_running_total(opening: int, rows: Sequence[int], closing: int) -> bool:
    """True when the opening balance plus every amount is exactly the closing balance."""
    return opening + sum(rows) == closing


def check_running_balances(opening: int, amounts: Sequence[int], balances: Sequence[int]) -> bool:
    """True when each row's printed running balance is exactly the previous one (the
    opening balance, for the first row) plus the row's amount. Balances may be negative."""
    if len(amounts) != len(balances):
        return False
    previous = opening
    for amount, balance in zip(amounts, balances, strict=True):
        if previous + amount != balance:
            return False
        previous = balance
    return True


def check_sum(parts: Sequence[int], total: int) -> bool:
    """True when the parts, each with its own sign, add up to exactly the total."""
    return sum(parts) == total


_SYMBOLS = "$£€"
_DIGITS = re.compile(r"[0-9]+", re.ASCII)


def _integer_part(text: str, thousands: str) -> str:
    """Digits of the integer part. Separators must sit in proper groups of three, all the
    same character, so "12,34" or "1,2" can't be misread as a different amount."""
    if _DIGITS.fullmatch(text):
        return text
    for mark in thousands:
        if re.fullmatch(rf"[0-9]{{1,3}}(?:{re.escape(mark)}[0-9]{{3}})+", text, re.ASCII):
            return text.replace(mark, "")
    raise ValueError("misplaced thousands separator")


def parse_amount(text: str, currency: str, *, decimal: str = ".", symbols: bool = True) -> int:
    """Parse an amount printed in a file into minor units. Raises `ValueError`.

    Accepts a sign, a leading `$ £ €` (unless `symbols` is False), and thousands separators
    (`'`, a space, and `,` when the decimal mark is `.`) in groups of three. Refuses empty
    text, exponents, extra decimal marks, misplaced separators and extra decimal places.

    The symbol isn't checked against `currency`. Pass `symbols=False` for a column whose
    currency comes from elsewhere, so `$5.00` in a CHF column is refused rather than read
    as CHF, or use `parse_symbol_amount` when the symbol is the currency's only mark.
    """
    if decimal not in (".", ","):
        raise ValueError("decimal mark must be '.' or ','")
    cleaned = text.strip()
    sign = ""
    if cleaned[:1] in ("-", "+"):
        sign, cleaned = cleaned[0], cleaned[1:].lstrip()
    if symbols and cleaned[:1] and cleaned[0] in _SYMBOLS:
        cleaned = cleaned[1:].lstrip()
    parts = cleaned.split(decimal)
    if len(parts) > 2:
        raise ValueError("too many decimal marks")
    thousands = "' " + ("," if decimal == "." else "")
    integer = _integer_part(parts[0], thousands)
    fraction = parts[1] if len(parts) == 2 else None
    if fraction is not None and not _DIGITS.fullmatch(fraction):
        raise ValueError("not an amount")
    value = Decimal(integer if fraction is None else f"{integer}.{fraction}")
    return minor_units(-value if sign == "-" else value, currency)


def parse_symbol_amount(text: str, symbol: str, currency: str) -> int:
    """Parse an amount that must carry `symbol` between its sign and its digits, like
    `$1,234.56` or `-$1,234.56`, into minor units. Raises `ValueError` for no symbol,
    another symbol (a `£` statement must not read as dollars) or a sign after the symbol."""
    cleaned = text.strip()
    sign = ""
    if cleaned[:1] in ("-", "+"):
        sign, cleaned = cleaned[0], cleaned[1:].lstrip()
    if not symbol or not cleaned.startswith(symbol):
        raise ValueError("missing currency symbol")
    rest = cleaned[len(symbol) :].lstrip()
    if rest[:1] in ("-", "+"):
        raise ValueError("sign after the currency symbol")
    return parse_amount(sign + rest, currency, symbols=False)
