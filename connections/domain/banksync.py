"""Pure parsing of BankSync account lists. No Django, no network."""

import re
from collections.abc import Mapping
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
