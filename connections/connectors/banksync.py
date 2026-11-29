"""BankSync: a read-only HTTP client, and the connector built on it.

The client can only send GET requests to five known paths. Error text carries the status,
a short BankSync reference and our own code, never the response body.
"""

import json
import re
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any

import httpx
from django.utils import timezone

from connections.connectors.base import (
    AccountInfo,
    ConnectorError,
    RawPayload,
    SkipAccount,
)
from connections.domain.banksync import parse_accounts
from connections.domain.ids import ID_PATTERN
from connections.domain.raw import content_hash
from spending.errors import SafeError

_ID = ID_PATTERN
# The only requests this client will ever make. Anything else raises before it is sent.
ALLOWED_PATHS = tuple(
    re.compile(p)
    for p in (
        r"/v1/whoami",
        r"/v1/banks",
        rf"/v1/banks/{_ID}/accounts",
        rf"/v1/banks/{_ID}/accounts/{_ID}/transactions",
        rf"/v1/banks/{_ID}/accounts/{_ID}/balances",
    )
)
_TRANSACTIONS = re.compile(rf"/v1/banks/{_ID}/accounts/{_ID}/transactions")
_BALANCES = re.compile(rf"/v1/banks/{_ID}/accounts/{_ID}/balances")
_SAFE_TOKEN = re.compile(r"[A-Za-z0-9_-]{1,64}")
_UNSAFE_CHARS = re.compile(r"[^A-Za-z0-9_-]")
_MAX_RETRY_AFTER = 120
_DEFAULT_RETRY_AFTER = 60


class RestartPagination(SafeError):
    """BankSync lost the cursor: start this date window again."""


class NoBalance(SafeError):
    """The provider doesn't report balances for this account (501)."""


@dataclass(frozen=True, slots=True)
class BankSyncResponse:
    body: dict[str, Any]  # Decimals already turned into str
    cache: str  # X-BankSync-Cache or ""
    age: int | None  # Age header


def _jsonable(value: Any) -> Any:
    """Turn every Decimal into its exact string so the payload is JSON-safe."""
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, dict):
        return {k: _jsonable(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_jsonable(v) for v in value]
    return value


def make_http_client() -> httpx.Client:
    return httpx.Client(base_url=BankSyncClient.BASE_URL, timeout=httpx.Timeout(30, connect=10))


def _safe_token(value: Any) -> str:
    """A BankSync code or reference, only if it is short and plain. Else empty."""
    return value if isinstance(value, str) and _SAFE_TOKEN.fullmatch(value) else ""


def _parse(text: str) -> Any:
    try:
        return json.loads(text, parse_float=Decimal)
    except ValueError:
        return None


class BankSyncClient:
    BASE_URL = "https://api.banksync.io"

    def __init__(
        self,
        http: httpx.Client,
        api_key: str,
        *,
        requests_per_minute: int,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        max_retries: int = 3,
    ) -> None:
        if requests_per_minute < 1:
            raise ValueError("requests_per_minute must be at least 1")
        self._http = http
        self._api_key = api_key
        self._interval = 66 / requests_per_minute  # 60 / rpm, plus a 10% margin
        self._clock = clock
        self._sleep = sleep
        self._max_retries = max_retries
        self._last_request: float | None = None

    def __repr__(self) -> str:
        return "BankSyncClient()"

    def get(self, path: str, params: Mapping[str, str] | None = None) -> BankSyncResponse:
        if not any(p.fullmatch(path) for p in ALLOWED_PATHS):
            raise ValueError("path is not an allowed BankSync GET endpoint")
        retries = 0
        while True:
            self._space_out()
            response = self._send(path, params)
            if response.status_code != 429:
                return self._handle(path, response)
            if retries >= self._max_retries:
                code, ref = self._error_ids(self._error_body(response))
                raise ConnectorError("rate_limited", status=429, reference=ref, provider_code=code)
            retries += 1
            self._sleep(self._retry_after(response))

    def _space_out(self) -> None:
        if self._last_request is not None:
            wait = self._interval - (self._clock() - self._last_request)
            if wait > 0:
                self._sleep(wait)
        self._last_request = self._clock()

    def _send(self, path: str, params: Mapping[str, str] | None) -> httpx.Response:
        try:
            return self._http.request(
                "GET", path, params=params, headers={"X-API-Key": self._api_key}
            )
        except httpx.HTTPError:
            # Not chained: httpx messages can quote the URL, which holds query values.
            raise ConnectorError("provider_unavailable") from None

    @staticmethod
    def _retry_after(response: httpx.Response) -> int:
        try:
            seconds = int(response.headers.get("Retry-After", ""))
        except ValueError:
            seconds = _DEFAULT_RETRY_AFTER
        return max(0, min(seconds, _MAX_RETRY_AFTER))

    @staticmethod
    def _error_body(response: httpx.Response) -> dict[str, Any]:
        body = _parse(response.text)
        return body if isinstance(body, dict) else {}

    @staticmethod
    def _error_ids(body: dict[str, Any]) -> tuple[str, str]:
        """BankSync's own code and reference, whether top level or inside an `error` object."""
        nested = body.get("error")
        source = nested if isinstance(nested, dict) else body
        raw_code = source.get("code", body.get("code"))
        if isinstance(raw_code, str):
            raw_code = _UNSAFE_CHARS.sub("", raw_code)
        ref = source.get("referenceId", body.get("referenceId"))
        return _safe_token(raw_code), _safe_token(ref)

    @staticmethod
    def _conflict_signals(body: dict[str, Any]) -> tuple[set[str], set[str]]:
        """Every `code` and `recovery.action` on a 409, top level and inside `error`.

        BankSync puts these at either level, so looking at only one of them turns a
        lapsed consent into a generic failure. These are only compared, never stored.
        """
        nested = body.get("error")
        levels = [body, nested] if isinstance(nested, dict) else [body]
        codes: set[str] = set()
        actions: set[str] = set()
        for level in levels:
            code = level.get("code")
            if isinstance(code, str):
                codes.add(code)
            recovery = level.get("recovery")
            action = recovery.get("action") if isinstance(recovery, dict) else None
            if isinstance(action, str):
                actions.add(action)
        return codes, actions

    def _handle(self, path: str, response: httpx.Response) -> BankSyncResponse:
        status = response.status_code
        if 200 <= status < 300:
            return self._success(response)
        body = self._error_body(response)
        pcode, ref = self._error_ids(body)
        if status in (401, 403):
            raise ConnectorError("auth_failed", status=status, reference=ref, provider_code=pcode)
        if status == 409:
            codes, actions = self._conflict_signals(body)
            # Reconnect beats restart: a fresh cursor can't fix a lapsed consent.
            if "reconnect" in actions or "reauth_required" in codes:
                raise ConnectorError(
                    "reauth_required", status=status, reference=ref, provider_code=pcode
                )
            if "restart_pagination" in actions and _TRANSACTIONS.fullmatch(path):
                raise RestartPagination("restart_pagination")
            raise ConnectorError("bad_response", status=status, reference=ref, provider_code=pcode)
        if status == 423:
            raise ConnectorError(
                "provider_restricted", status=status, reference=ref, provider_code=pcode
            )
        if status == 425:
            # One account not being ready is skipped. Anywhere else it is the whole bank.
            if _TRANSACTIONS.fullmatch(path) or _BALANCES.fullmatch(path):
                raise SkipAccount("not_ready")
            raise ConnectorError("not_ready", status=status, reference=ref, provider_code=pcode)
        if status == 501:
            # Only balances may be unsupported. Anywhere else it is a surprise.
            if _BALANCES.fullmatch(path):
                raise NoBalance("no_balance")
            raise ConnectorError("bad_response", status=status, reference=ref, provider_code=pcode)
        if status >= 500:
            raise ConnectorError(
                "provider_unavailable", status=status, reference=ref, provider_code=pcode
            )
        # Any other 4xx (400, 404, ...) means we sent something BankSync didn't expect.
        raise ConnectorError("bad_response", status=status, reference=ref, provider_code=pcode)

    def _success(self, response: httpx.Response) -> BankSyncResponse:
        body = _parse(response.text)
        if not isinstance(body, dict) or body.get("success") is not True:
            raise ConnectorError("bad_response", status=response.status_code)
        age_text = response.headers.get("Age", "")
        return BankSyncResponse(
            body=_jsonable(body),
            cache=response.headers.get("X-BankSync-Cache", ""),
            age=int(age_text) if age_text.isascii() and age_text.isdigit() else None,
        )


class BankSyncConnector:
    """Reads one BankSync bank (a Connection) through a shared client."""

    def __init__(self, client: BankSyncClient, bank_id: str) -> None:
        self._client = client
        self._bank_id = bank_id

    def _base(self) -> str:
        return f"/v1/banks/{self._bank_id}/accounts"

    def list_accounts(self) -> tuple[RawPayload, list[AccountInfo]]:
        response = self._client.get(self._base())
        infos = parse_accounts(response.body)
        # accountNumber is never stored (spec 4.3), so drop it before the payload is built.
        body = {
            **response.body,
            "data": [
                {k: v for k, v in entry.items() if k != "accountNumber"}
                for entry in response.body["data"]
            ],
        }
        payload = {"source": "banksync", "bank_id": self._bank_id, "body": body}
        return RawPayload("accounts", payload, timezone.now()), infos

    def fetch_transactions(self, account_external_id: str, since: date, until: date) -> RawPayload:
        try:
            gathered = self._read_window(account_external_id, since, until)
        except RestartPagination:
            # BankSync lost the cursor: throw the pages away and read the window again, once.
            try:
                gathered = self._read_window(account_external_id, since, until)
            except RestartPagination:
                raise ConnectorError("pagination_failed") from None
        pages, cache, age = gathered
        payload: dict[str, Any] = {
            "source": "banksync",
            "bank_id": self._bank_id,
            "account_id": account_external_id,
            "from": since.isoformat(),
            "to": until.isoformat(),
            "pages": pages,
            "cache": cache,
            "age": age,
        }
        payload["content_hash"] = content_hash(payload)
        return RawPayload("transactions", payload, timezone.now(), account_external_id)

    def _read_window(
        self, account_id: str, since: date, until: date
    ) -> tuple[list[list[Any]], list[str], list[int | None]]:
        path = f"{self._base()}/{account_id}/transactions"
        params = {"from": since.isoformat(), "to": until.isoformat()}
        pages: list[list[Any]] = []
        cache: list[str] = []
        age: list[int | None] = []
        seen_cursors: set[str] = set()
        while True:
            response = self._client.get(path, params)
            data, meta = response.body.get("data"), response.body.get("meta")
            if not isinstance(data, list) or not isinstance(meta, dict):
                raise ConnectorError("bad_response")
            pages.append(data)
            cache.append(response.cache)
            age.append(response.age)
            if not meta.get("hasMore"):
                return pages, cache, age
            cursor = meta.get("cursor")
            if not isinstance(cursor, str) or not cursor or cursor in seen_cursors:
                raise ConnectorError("bad_response")
            seen_cursors.add(cursor)
            params = {**params, "cursor": cursor}

    def fetch_balance(self, account_external_id: str) -> RawPayload | None:
        try:
            response = self._client.get(f"{self._base()}/{account_external_id}/balances")
        except NoBalance:
            return None
        body = response.body.get("data")
        if not isinstance(body, dict):
            raise ConnectorError("bad_response")
        payload: dict[str, Any] = {
            "source": "banksync",
            "bank_id": self._bank_id,
            "account_id": account_external_id,
            "body": body,
            "cache": [response.cache],
            "age": [response.age],
        }
        payload["content_hash"] = content_hash(payload)
        return RawPayload("balances", payload, timezone.now(), account_external_id)
