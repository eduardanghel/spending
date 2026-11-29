"""Frankfurter: ECB reference rates, EUR-based, read-only.

Rates are parsed straight to `Decimal`. Errors carry the status and our own code, never
the response body. The quote type lives in `connections.domain.ecb`, so pure domain code
never imports this client.
"""

import json
from datetime import date
from decimal import Decimal
from typing import Any

import httpx

from connections.connectors.base import ConnectorError
from connections.domain.ecb import EcbQuote
from spending.money import currency_code

BASE_URL = "https://api.frankfurter.dev"
_UNAVAILABLE = "provider_unavailable"


def make_frankfurter_client() -> httpx.Client:
    return httpx.Client(base_url=BASE_URL, timeout=httpx.Timeout(30, connect=10))


def _row(item: Any, status: int) -> EcbQuote | None:
    """One quote, None for a code we don't know, ConnectorError if the shape is wrong."""
    if not isinstance(item, dict):
        raise ConnectorError(_UNAVAILABLE, status=status)
    day, quote, rate = item.get("date"), item.get("quote"), item.get("rate")
    if not isinstance(day, str) or not isinstance(quote, str) or not isinstance(rate, Decimal):
        raise ConnectorError(_UNAVAILABLE, status=status)
    if not rate.is_finite() or rate <= 0:
        raise ConnectorError(_UNAVAILABLE, status=status)
    try:
        parsed_day = date.fromisoformat(day)
    except ValueError:
        raise ConnectorError(_UNAVAILABLE, status=status) from None
    try:
        code = currency_code(quote)
    except ValueError:
        return None
    return EcbQuote(parsed_day, code, rate)


def fetch_ecb_quotes(http: httpx.Client, start: date, end: date) -> list[EcbQuote]:
    """Every ECB quote published from `start` to `end`. Weekends and holidays are absent."""
    try:
        response = http.get(
            "/v2/rates",
            params={
                "from": start.isoformat(),
                "to": end.isoformat(),
                "base": "EUR",
                "providers": "ecb",
            },
        )
    except httpx.HTTPError:
        raise ConnectorError(_UNAVAILABLE) from None
    status = response.status_code
    if status >= 400:
        raise ConnectorError(_UNAVAILABLE, status=status)
    try:
        body = json.loads(response.text, parse_float=Decimal, parse_int=Decimal)
    except ValueError:
        raise ConnectorError(_UNAVAILABLE, status=status) from None
    if not isinstance(body, list):
        raise ConnectorError(_UNAVAILABLE, status=status)
    rows = (_row(item, status) for item in body)
    return [q for q in rows if q is not None]
