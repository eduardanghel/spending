"""The contract every provider connector implements.

A connector maps one provider's API to raw payloads and knows nothing about ledger
transactions. Connectors are read-only: no payment, transfer or order endpoints.
"""

from dataclasses import dataclass
from datetime import date, datetime
from typing import Any, Protocol

from spending.errors import SafeError


@dataclass(frozen=True, slots=True)
class RawPayload:
    kind: str  # a RawRecord.Kind value
    payload: dict[str, Any]  # JSON-safe; numbers from providers as exact strings
    fetched_at: datetime
    account_external_id: str = ""  # "" for connection-level payloads


@dataclass(frozen=True, slots=True)
class AccountInfo:
    external_id: str
    name: str
    currency: str
    type: str | None  # an Account.Type value, or None when unknown
    raw_type: str = ""  # the provider's own type label, for the unknown-type warning


class ConnectorError(SafeError):
    """A provider call failed. Carries only a code, an HTTP status and a provider reference."""

    def __init__(self, code: str, *, status: int | None = None, reference: str = "") -> None:
        self.code = code
        self.status = status
        self.reference = reference
        super().__init__(code, status, reference)

    def __str__(self) -> str:
        details: list[str] = []
        if self.status is not None:
            details.append(f"status {self.status}")
        if self.reference:
            details.append(f"ref {self.reference}")
        return f"{self.code} ({', '.join(details)})" if details else self.code


class SkipAccount(SafeError):
    """Skip this account for this run (for example the provider answered 425)."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


class Connector(Protocol):
    def list_accounts(self) -> tuple[RawPayload, list[AccountInfo]]: ...

    def fetch_transactions(
        self, account_external_id: str, since: date, until: date
    ) -> RawPayload: ...

    def fetch_balance(self, account_external_id: str) -> RawPayload | None: ...
