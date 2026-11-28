"""Pure parsing of BankSync bank and account lists. No Django, no network."""

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from connections.connectors.base import AccountInfo, ConnectorError
from connections.domain.ids import ID_RE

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
