"""SWIFT MT940 bank statements, parsed with the `mt-940` package.

The package only tokenises the file. Its own transaction list lets a `:61:` without a
type code be overwritten by the next one, and its statement data keeps only the last
statement's balances, so this module records every tag in file order through the
package's processor hooks and builds the statements from that record itself.
"""

from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import date
from decimal import Decimal
from typing import Any

from mt940.models import Balance, Transactions
from mt940.options import Options

from connections.domain.hints import FlowHint
from connections.domain.statements import (
    Statement,
    StatementAccount,
    StatementBalance,
    StatementError,
    StatementRow,
    check_running_total,
    mt940_direction,
    normalise_description,
    signed_amount,
    statement_account_id,
)
from spending.money import currency_code, minor_units

FORMAT = "mt940"

_BOM = b"\xef\xbb\xbf"
_NO_REFERENCE = "nonref"  # the SWIFT placeholder for "the bank gave none"
_HINTS = {"NTRF": FlowHint.TRANSFER, "NCHG": FlowHint.FEE, "NINT": FlowHint.INTEREST}


class _Bad(Exception):
    """Internal: the file is malformed. Becomes `StatementError("bad_file")`."""


@dataclass(slots=True)
class _Segment:
    """One statement: an opening balance, its entries, and the closing balance."""

    account: str
    currency: str
    opening: int
    opened_on: date
    rows: list[StatementRow] = field(default_factory=list)
    entry: dict[str, Any] | None = None  # the :61: an immediately following :86: joins


@dataclass(slots=True)
class _Account:
    currency: str
    opened_on: date  # the earliest opening balance's date
    rows: list[StatementRow] = field(default_factory=list)
    closing: StatementBalance | None = None


def _text(data: bytes) -> str:
    return data.removeprefix(_BOM).decode("latin-1")


def _plain(value: date) -> date:
    return date(value.year, value.month, value.day)


def _signed(magnitude: Decimal, status: object, currency: str) -> int:
    # The package may sign the amount already, so the mark alone decides.
    try:
        return signed_amount(minor_units(abs(magnitude), currency), mt940_direction(status))
    except ValueError:
        raise _Bad from None


class _Builder:
    """Turns the tags, in file order, into accounts. Every statement must balance.

    With `keep_copies` a statement keeps the entries an earlier one in the file already
    holds, as every file was read before #210.
    """

    def __init__(self, *, keep_copies: bool = False) -> None:
        self.events: list[tuple[str, Any]] = []
        self.accounts: dict[str, _Account] = {}
        self.keep_copies = keep_copies

    def hook(self, kind: str, key: str) -> Callable[..., dict[str, Any]]:
        def record(
            _transactions: Any, _tag: Any, _tag_dict: Any, result: dict[str, Any]
        ) -> dict[str, Any]:
            self.events.append((kind, result.get(key) if key else dict(result)))
            return result

        return record

    def processors(self) -> dict[str, list[Callable[..., dict[str, Any]]]]:
        defaults = Transactions.DEFAULT_PROCESSORS
        return {
            "post_account_identification": [self.hook("account", "account_identification")],
            "post_final_opening_balance": [self.hook("opening", "final_opening_balance")],
            "post_intermediate_opening_balance": [
                self.hook("opening", "intermediate_opening_balance")
            ],
            "post_statement": [*defaults["post_statement"], self.hook("entry", "")],
            # Replaces the default, which rewrites structured (German) :86: text.
            "post_transaction_details": [self.hook("details", "transaction_details")],
            "post_final_closing_balance": [self.hook("closing", "final_closing_balance")],
            "post_intermediate_closing_balance": [
                self.hook("closing", "intermediate_closing_balance")
            ],
        }

    def build(self) -> list[StatementAccount]:
        account = ""
        segment: _Segment | None = None
        for kind, value in self.events:
            if segment is not None and segment.entry is not None:
                details = str(value or "") if kind == "details" else ""
                segment.rows.append(self._row(segment.entry, details, segment.currency))
                segment.entry = None
            if kind == "details":  # joins the entry before it, if any
                continue
            if kind == "account":
                if segment is not None:
                    raise _Bad
                account = str(value or "").strip()
            elif kind == "opening":
                if segment is not None or not account:
                    raise _Bad
                currency, amount = self._balance(value)
                segment = _Segment(account, currency, amount, self._date(value))
            elif kind == "entry":
                if segment is None:
                    raise _Bad
                segment.entry = value
            elif kind == "closing":
                if segment is None:
                    raise _Bad
                self._close(segment, value)
                segment = None
        if segment is not None:
            raise _Bad
        # An account with no movements still has its balance, so it is kept.
        return [self._account(key, acc) for key, acc in self.accounts.items()]

    @staticmethod
    def _balance(balance: object) -> tuple[str, int]:
        if not isinstance(balance, Balance) or balance.amount is None:
            raise _Bad
        amount = balance.amount
        if isinstance(amount, str):
            raise _Bad
        currency = currency_code(amount.currency)
        return currency, _signed(amount.amount, balance.status, currency)

    @staticmethod
    def _date(balance: object) -> date:
        if not isinstance(balance, Balance) or not isinstance(balance.date, date):
            raise _Bad
        return _plain(balance.date)

    @staticmethod
    def _row(entry: dict[str, Any], details: str, currency: str) -> StatementRow:
        value_on = _plain(entry["date"])
        entry_date = entry.get("entry_date")
        description = " ".join(f"{entry.get('extra_details') or ''} {details}".split())
        reference = str(entry.get("bank_reference") or "").strip()
        if reference.casefold() == _NO_REFERENCE:
            reference = ""
        hint = _HINTS.get(str(entry.get("id") or "").strip())
        return StatementRow(
            booked_on=_plain(entry_date) if isinstance(entry_date, date) else value_on,
            value_on=value_on,
            amount=_signed(entry["amount"].amount, entry.get("status"), currency),
            currency=currency,
            description=description,
            merchant_raw=description,
            external_id=reference or None,
            flow_hint=hint.value if hint else "",
            reference=reference,
        )

    def _close(self, segment: _Segment, balance: object) -> None:
        currency, closing = self._balance(balance)
        as_of = self._date(balance)
        if currency != segment.currency:
            raise _Bad
        if not check_running_total(segment.opening, [r.amount for r in segment.rows], closing):
            raise StatementError("balance_mismatch")
        account = self.accounts.setdefault(segment.account, _Account(currency, segment.opened_on))
        if account.currency != currency:
            raise _Bad
        if self.keep_copies:
            account.rows.extend(segment.rows)
        else:
            account.rows.extend(_new_rows(account.rows, segment.rows))
        account.opened_on = min(account.opened_on, segment.opened_on)
        if account.closing is None or as_of >= account.closing.as_of:
            account.closing = StatementBalance(as_of, closing, currency)

    @staticmethod
    def _keyed(rows: list[StatementRow]) -> list[StatementRow]:
        """Normalise dedupes an account's rows by `external_id`, so a reference keys a row
        only when no other row of the account in this file shares it. The rest fall back
        to the occurrence key, and keep their `reference` so normalise can find a row that
        another file keyed by it."""
        counts = Counter(row.reference for row in rows)
        return [
            row if row.reference and counts[row.reference] == 1 else replace(row, external_id=None)
            for row in rows
        ]

    @staticmethod
    def _account(identifier: str, account: _Account) -> StatementAccount:
        rows = _Builder._keyed(account.rows)
        if account.closing is None:  # every kept statement has closed
            raise _Bad
        booked = [row.booked_on for row in rows]
        if not booked:  # balances only: the window is the statements' own period
            booked = [account.opened_on]
        # Up to the newest closing balance, even when its statement booked nothing, so a
        # re-normalise from that date still finds the record that writes it.
        booked.append(account.closing.as_of)
        return StatementAccount(
            external_id=statement_account_id(FORMAT, identifier),
            name="Account …" + "".join(identifier.split())[-4:],
            currency=account.currency,
            type="current",
            since=min(booked),
            until=max(booked),
            rows=rows,
            rejected=[],
            closing=account.closing,
            skipped={},
        )


def _copy_key(row: StatementRow) -> tuple[str, date, int, str, str]:
    return (
        row.reference,
        row.booked_on,
        row.amount,
        row.currency,
        normalise_description(row.description),
    )


def _new_rows(earlier: list[StatementRow], rows: list[StatementRow]) -> list[StatementRow]:
    """`rows` of a statement without the ones an earlier statement in the file already holds.

    Overlapping statements repeat the entries they share, so an entry with the same
    reference, date, amount and description is one booking. Each earlier copy accounts
    for one repeat. A row without a reference can't be told from a second booking, so it
    is always kept, as is a repeat inside one statement.
    """
    held = Counter(_copy_key(row) for row in earlier if row.reference)
    kept = []
    for row in rows:
        key = _copy_key(row)
        if row.reference and held[key]:
            held[key] -= 1
            continue
        kept.append(row)
    return kept


class Mt940Importer:
    format = FORMAT

    def detect(self, filename: str, head: bytes) -> bool:
        start = _text(head[:1024]).lstrip()
        return start.startswith(("{1:", ":20:"))

    def parse(self, data: bytes) -> Statement:
        return _parse(data, _Builder())


def parse_keeping_copies(data: bytes) -> Statement:
    """`data` read as it was before #210: overlapping statements in one file book every
    copy of the entries they share. Only for finding the rows such reads left behind."""
    return _parse(data, _Builder(keep_copies=True))


def _parse(data: bytes, builder: _Builder) -> Statement:
    try:
        transactions = Transactions(
            processors=builder.processors(), options=Options(unbounded_details=True)
        )
        transactions.parse(_text(data))
        accounts = builder.build()
    except StatementError:
        raise
    except Exception:
        # Parser messages can quote the file, so only the code leaves this module.
        raise StatementError("bad_file") from None
    if not accounts:
        raise StatementError("no_accounts")
    return Statement(format=FORMAT, accounts=accounts)


MT940_IMPORTER = Mt940Importer()
