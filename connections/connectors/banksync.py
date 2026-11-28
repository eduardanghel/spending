"""BankSync: a read-only HTTP client, and (in later tasks) the connector built on it.

The client can only send GET requests to five known paths. Error text carries the status,
a short BankSync reference and our own code, never the response body.
"""

import json
import re
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

import httpx

from connections.connectors.base import ConnectorError, SkipAccount
from connections.domain.ids import ID_PATTERN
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
                raise ConnectorError(
                    "rate_limited", status=429, reference=self._reference(response)
                )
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

    def _reference(self, response: httpx.Response) -> str:
        return _safe_token(self._error_body(response).get("referenceId"))

    def _handle(self, path: str, response: httpx.Response) -> BankSyncResponse:
        status = response.status_code
        if 200 <= status < 300:
            return self._success(response)
        body = self._error_body(response)
        ref = _safe_token(body.get("referenceId"))
        if status in (401, 403):
            raise ConnectorError("auth_failed", status=status, reference=ref)
        if status == 409:
            recovery = body.get("recovery")
            action = recovery.get("action") if isinstance(recovery, dict) else None
            if action == "reconnect" or body.get("code") == "reauth_required":
                raise ConnectorError("reauth_required", status=status, reference=ref)
            if action == "restart_pagination" and _TRANSACTIONS.fullmatch(path):
                raise RestartPagination("restart_pagination")
            raise ConnectorError("bad_response", status=status, reference=ref)
        if status == 423:
            raise ConnectorError("provider_restricted", status=status, reference=ref)
        if status == 425:
            # One account not being ready is skipped. Anywhere else it is the whole bank.
            if _TRANSACTIONS.fullmatch(path) or _BALANCES.fullmatch(path):
                raise SkipAccount("not_ready")
            raise ConnectorError("not_ready", status=status, reference=ref)
        if status == 501:
            # Only balances may be unsupported. Anywhere else it is a surprise.
            if _BALANCES.fullmatch(path):
                raise NoBalance("no_balance")
            raise ConnectorError("bad_response", status=status, reference=ref)
        if status >= 500:
            raise ConnectorError("provider_unavailable", status=status, reference=ref)
        # Any other 4xx (400, 404, ...) means we sent something BankSync didn't expect.
        raise ConnectorError("bad_response", status=status, reference=ref)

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
