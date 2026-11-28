"""An in-memory Connector for tests of the ingest service."""

from collections.abc import Callable, Sequence
from datetime import UTC, date, datetime
from typing import Any

from connections.connectors.base import AccountInfo, RawPayload
from connections.models import RawRecord

TransactionsConfig = Sequence[RawPayload] | Callable[[str, date, date], RawPayload]


class FakeConnector:
    """Satisfies the Connector protocol from configuration.

    accounts: returned by list_accounts, wrapped in an accounts RawPayload.
    windows: transactions by account external id. Either a sequence of payloads, returned in
        call order (the last one repeats once the sequence runs out), or a callable taking
        (account_external_id, since, until).
    balances: balance payload by account external id; a missing id or None means no balance.
    errors: exception to raise on a specific call, keyed by ("list_accounts",),
        ("transactions", account_id, call_index) or ("balance", account_id). call_index counts
        fetch_transactions calls for that account from 0.
    calls: every call as (method, args), in order.
    """

    def __init__(
        self,
        accounts: list[AccountInfo] | None = None,
        windows: dict[str, TransactionsConfig] | None = None,
        balances: dict[str, RawPayload | None] | None = None,
        errors: dict[tuple[Any, ...], Exception] | None = None,
    ) -> None:
        self.accounts = accounts or []
        self.windows = windows or {}
        self.balances = balances or {}
        self.errors = errors or {}
        self.calls: list[tuple[str, tuple[Any, ...]]] = []
        self._transaction_calls: dict[str, int] = {}

    def list_accounts(self) -> tuple[RawPayload, list[AccountInfo]]:
        self.calls.append(("list_accounts", ()))
        self._raise(("list_accounts",))
        payload = RawPayload(
            kind=RawRecord.Kind.ACCOUNTS,
            payload={"accounts": [a.external_id for a in self.accounts]},
            fetched_at=datetime.now(UTC),
        )
        return payload, list(self.accounts)

    def fetch_transactions(self, account_external_id: str, since: date, until: date) -> RawPayload:
        self.calls.append(("fetch_transactions", (account_external_id, since, until)))
        index = self._transaction_calls.get(account_external_id, 0)
        self._transaction_calls[account_external_id] = index + 1
        self._raise(("transactions", account_external_id, index))
        config = self.windows.get(account_external_id, [])
        if callable(config):
            return config(account_external_id, since, until)
        if config:
            return config[min(index, len(config) - 1)]
        return RawPayload(
            kind=RawRecord.Kind.TRANSACTIONS,
            payload={
                "source": "fake",
                "account_id": account_external_id,
                "from": since.isoformat(),
                "to": until.isoformat(),
                "pages": [],
            },
            fetched_at=datetime.now(UTC),
            account_external_id=account_external_id,
        )

    def fetch_balance(self, account_external_id: str) -> RawPayload | None:
        self.calls.append(("fetch_balance", (account_external_id,)))
        self._raise(("balance", account_external_id))
        return self.balances.get(account_external_id)

    def _raise(self, key: tuple[Any, ...]) -> None:
        if key in self.errors:
            raise self.errors[key]
