"""Pure parsing of BankSync bank and account lists. No Django, no network."""

import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, tzinfo
from decimal import Decimal
from typing import Any

from connections.connectors.base import AccountInfo, ConnectorError
from connections.domain.hints import FlowHint
from connections.domain.ids import ID_RE
from connections.domain.statements import Rejected
from spending.money import currency_code, minor_units

# Keys are case-folded with "-", "_" and spaces removed (see _normalise).
ACCOUNT_TYPES: dict[str, str] = {
    "checking": "current",
    "current": "current",
    "savings": "savings",
    "credit": "card",
    "creditcard": "card",
    "loan": "loan",
    "mortgage": "loan",
    "investment": "broker",
    "brokerage": "broker",
}

_CURRENCY = re.compile(r"[A-Z]{3}")
_MAX_ID = 255  # the external_id columns
_UNSAFE = re.compile(r"[^A-Za-z0-9_-]")
_REAUTH = re.compile(r"reauth|login|reconnect|consent|expired", re.IGNORECASE)
_STATUS_PREFIX = "banksync:"
_MAX_LAST_ERROR = 64
_MAX_ADJUSTED = 14  # up to 10^15 major units


def _normalise(label: str) -> str:
    return re.sub(r"[-_\s]+", "", label.casefold())


def parse_accounts(body: Mapping[str, Any]) -> list[AccountInfo]:
    data = body.get("data")
    if not isinstance(data, list):
        raise ConnectorError("bad_response")
    accounts: list[AccountInfo] = []
    for entry in data:
        if not isinstance(entry, dict):
            raise ConnectorError("bad_response")
        ext_id, currency = entry.get("id"), entry.get("currency")
        if not isinstance(ext_id, str) or not ID_RE.fullmatch(ext_id):
            raise ConnectorError("bad_response")
        if not isinstance(currency, str):
            raise ConnectorError("bad_response")
        currency = currency.upper()
        if not _CURRENCY.fullmatch(currency):
            raise ConnectorError("bad_response")
        raw_type = entry.get("accountType")
        raw_type = raw_type if isinstance(raw_type, str) else ""
        name = entry.get("accountName")
        accounts.append(
            AccountInfo(
                external_id=ext_id,
                # A null or blank accountName falls back to the id, so the admin shows something.
                name=name.strip() if isinstance(name, str) and name.strip() else ext_id,
                currency=currency,
                type=ACCOUNT_TYPES.get(_normalise(raw_type)),
                raw_type=raw_type,
            )
        )
    return accounts


@dataclass(frozen=True, slots=True)
class BankInfo:
    """One bank from `/v1/banks`. Names are the provider's own, never matched against code."""

    id: str
    name: str
    institution_id: str  # "" when BankSync sends none
    connection_status: Mapping[str, Any] | None


def parse_banks(body: Mapping[str, Any]) -> list[BankInfo]:
    data = body.get("data")
    if not isinstance(data, list):
        raise ConnectorError("bad_response")
    banks: list[BankInfo] = []
    for entry in data:
        if not isinstance(entry, dict):
            raise ConnectorError("bad_response")
        bank_id, name = entry.get("id"), entry.get("name")
        institution_id = entry.get("institutionId")
        if not isinstance(bank_id, str) or not ID_RE.fullmatch(bank_id):
            raise ConnectorError("bad_response")
        if not isinstance(name, str) or not name.strip():
            raise ConnectorError("bad_response")
        if institution_id is None:
            institution_id = ""
        if not isinstance(institution_id, str) or len(institution_id) > _MAX_ID:
            raise ConnectorError("bad_response")
        status = entry.get("connectionStatus")
        banks.append(
            BankInfo(
                id=bank_id,
                name=name.strip(),
                institution_id=institution_id.strip(),
                connection_status=status if isinstance(status, dict) else None,
            )
        )
    return banks


def connection_status(connection_status: Mapping[str, Any] | None) -> tuple[str, str]:
    """Map a bank's `connectionStatus` to (Connection.Status value, last_error).

    Only `connected: false` is a problem. Its `errorCode` is kept as `banksync:<code>`,
    reduced to safe characters and cut to 64. A code that mentions reauth, login, reconnect,
    consent or expiry means the bank needs relinking in BankSync's app, so it's `expired`.
    """
    if connection_status is None or connection_status.get("connected") is not False:
        return "active", ""
    raw = connection_status.get("errorCode")
    code = _UNSAFE.sub("", raw) if isinstance(raw, str) else ""
    code = code or "unknown"
    status = "expired" if _REAUTH.search(code) else "error"
    return status, f"{_STATUS_PREFIX}{code}"[:_MAX_LAST_ERROR]


@dataclass(frozen=True, slots=True)
class NormalisedTransaction:
    external_id: str | None  # BankSync always sends one; a statement file may not
    booked_on: date
    amount: int  # minor units, negative is money out
    currency: str
    description: str
    merchant_raw: str
    pending: bool
    pending_of: str | None
    # The provider's structured location (a country code or name), as sent. BankSync
    # documents no such field (research R1), so its rows carry None and get no country.
    location: str | None = None
    # "" or a FlowHint value, from the row's documented `type` only.
    flow_hint: str = ""
    value_on: date | None = None
    # The row's position among identical rows of its read, for `dedupe_hash` when it has
    # no external id. BankSync rows always have one.
    occurrence: int = 0
    # The purchase in its own currency, when the file reports one other than the account's.
    original_amount: int | None = None
    original_currency: str = ""
    # A statement row's bank reference, set even when its file can't key the row by it;
    # normalise then keys the row against what is stored (`keyed_by_reference`).
    reference: str = ""


@dataclass(frozen=True, slots=True)
class ParsedWindow:
    account_external_id: str
    since: date
    until: date
    rows: list[NormalisedTransaction]
    rejected: list[Rejected]


class _Reject(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _number(value: Any) -> Decimal:
    """A stored decimal string or a `Decimal`. Anything else (a float, a bool) is a bad row."""
    if isinstance(value, bool) or not isinstance(value, str | int | Decimal):
        raise _Reject("bad_row")
    try:
        number = Decimal(str(value))
    except ArithmeticError:
        raise _Reject("bad_row") from None
    # Beyond any real amount, and too big to store; also keeps absurd exponents out.
    if not number.is_finite() or (number and number.adjusted() > _MAX_ADJUSTED):
        raise _Reject("bad_row")
    return number


def _minor(number: Decimal, currency: str) -> int:
    try:
        return minor_units(number, currency)
    except ValueError:
        raise _Reject("bad_precision") from None
    except ArithmeticError:
        raise _Reject("bad_row") from None


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


# BankSync documents `type` as debit, credit, transfer or fee (research R6). Only the last
# two say anything about the flow; `category` and `providerCategory` are never read.
_TYPE_HINTS = {"transfer": FlowHint.TRANSFER, "fee": FlowHint.FEE}


def flow_hint(row: Mapping[str, Any]) -> str:
    """The flow hint a row's `type` gives, or "" when it gives none."""
    hint = _TYPE_HINTS.get(_text(row.get("type")).casefold())
    return hint.value if hint else ""


def _parse_row(row: Any) -> NormalisedTransaction:
    if not isinstance(row, Mapping):
        raise _Reject("bad_row")
    external_id = _text(row.get("id"))
    if not external_id or len(external_id) > _MAX_ID:
        raise _Reject("bad_row")
    raw_date = row.get("date")
    try:
        if not isinstance(raw_date, str):
            raise ValueError
        booked_on = date.fromisoformat(raw_date[:10])
    except ValueError:
        raise _Reject("bad_row") from None
    raw_currency = row.get("currency")
    if not isinstance(raw_currency, str):
        raise _Reject("bad_row")
    try:
        # ISO 4217 decides, through `spending.money`: a code it doesn't list is refused,
        # never given a guessed number of decimals.
        currency = currency_code(raw_currency.strip().upper())
    except ValueError:
        raise _Reject("bad_currency") from None
    pending = row.get("pending")
    if not isinstance(pending, bool):
        raise _Reject("bad_row")
    for key in ("amount", "debitAmount", "creditAmount"):
        if key not in row:
            raise _Reject("bad_row")
    amount, debit, credit = (_number(row[key]) for key in ("amount", "debitAmount", "creditAmount"))
    amount_minor, debit_minor, credit_minor = (_minor(n, currency) for n in (amount, debit, credit))
    # Direction comes only from which side is set. The sign of `amount` is not trusted.
    # The sides are magnitudes, so a negative one contradicts the row's direction.
    if debit_minor < 0 or credit_minor < 0:
        raise _Reject("amount_mismatch")
    if debit_minor and credit_minor:
        raise _Reject("ambiguous_direction")
    side = debit_minor or credit_minor
    if abs(amount_minor) != side:
        raise _Reject("amount_mismatch")
    signed = -side if debit_minor else side
    description = _text(row.get("originalDescription")) or _text(row.get("description"))
    merchant = _text(row.get("merchantName")) or _text(row.get("description"))
    return NormalisedTransaction(
        external_id=external_id,
        booked_on=booked_on,
        amount=signed,
        currency=currency,
        description=description,
        merchant_raw=merchant,
        pending=pending,
        pending_of=_text(row.get("pendingTransactionId")) or None,
        flow_hint=flow_hint(row),
    )


def _envelope_date(envelope: Mapping[str, Any], key: str) -> date:
    value = envelope.get(key)
    try:
        if not isinstance(value, str):
            raise ValueError
        return date.fromisoformat(value)
    except ValueError:
        raise ValueError(f"window envelope has a bad {key!r}") from None


def parse_window(envelope: Mapping[str, Any]) -> ParsedWindow:
    """Parse one stored transaction window. A bad row is `Rejected`; a bad envelope raises."""
    account_id = envelope.get("account_id")
    if not isinstance(account_id, str) or not account_id:
        raise ValueError("window envelope has no account_id")
    since, until = _envelope_date(envelope, "from"), _envelope_date(envelope, "to")
    pages = envelope.get("pages")
    if not isinstance(pages, list) or not all(isinstance(p, list) for p in pages):
        raise ValueError("window envelope pages must be a list of lists")
    rows: list[NormalisedTransaction] = []
    rejected: list[Rejected] = []
    index = 0
    for page in pages:
        for raw in page:
            try:
                rows.append(_parse_row(raw))
            except _Reject as err:
                rejected.append(Rejected(index, err.reason))
            index += 1
    return ParsedWindow(account_id, since, until, rows, rejected)


@dataclass(frozen=True, slots=True)
class ParsedBalance:
    account_external_id: str
    as_of: date  # the local day the balance is for, in the caller's time zone
    amount: int  # minor units, as reported (the sign rule for cards is the stage's)
    currency: str


def _local_day(value: Any, tz: tzinfo) -> date | None:
    """The date in `tz` of a stored date or ISO datetime. None when absent."""
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        raise ValueError("balance date must be a string")
    text = value.strip()
    try:
        if len(text) == 10:
            return date.fromisoformat(text)
        moment = datetime.fromisoformat(text)
    except ValueError:
        raise ValueError("balance has a bad date") from None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment.astimezone(tz).date()


def _balance_currency(value: Any) -> str:
    if not isinstance(value, str):
        raise ValueError("balance has a bad currency")
    try:
        return currency_code(value.strip().upper())
    except ValueError:
        raise ValueError("balance has a bad currency") from None


def parse_balance(
    envelope: Mapping[str, Any], *, fetched_at: datetime, default_currency: str, tz: tzinfo
) -> ParsedBalance | None:
    """Parse one stored balance read. None when it carries no amount; a bad one raises.

    `as_of` is the day in `tz` (Eddie's `settings.TIME_ZONE`) of `balanceAsOf`, else
    `retrievedAt`, else when we fetched it.
    """
    account_id = envelope.get("account_id")
    if not isinstance(account_id, str) or not account_id:
        raise ValueError("balance envelope has no account_id")
    body = envelope.get("body")
    if not isinstance(body, Mapping):
        raise ValueError("balance envelope has no body")
    raw_amount = body.get("amount")
    if raw_amount is None:
        return None
    if isinstance(raw_amount, bool) or not isinstance(raw_amount, str | int | Decimal):
        raise ValueError("balance amount must be an exact decimal string")
    currency = _balance_currency(body.get("currency") or default_currency)
    try:
        number = Decimal(str(raw_amount).strip())
    except ArithmeticError:
        raise ValueError("balance has a bad amount") from None
    if not number.is_finite() or (number and number.adjusted() > _MAX_ADJUSTED):
        raise ValueError("balance has a bad amount")
    amount = minor_units(number, currency)
    as_of = (
        _local_day(body.get("balanceAsOf"), tz)
        or _local_day(body.get("retrievedAt"), tz)
        or fetched_at.astimezone(tz).date()
    )
    return ParsedBalance(account_id, as_of, amount, currency)
