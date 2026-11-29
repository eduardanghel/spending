from datetime import date
from decimal import Decimal
from pathlib import Path

import httpx
import pytest

from connections.connectors.base import ConnectorError
from connections.connectors.frankfurter import (
    BASE_URL,
    fetch_ecb_quotes,
    make_frankfurter_client,
)
from connections.domain.ecb import EcbQuote

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "frankfurter"
START, END = date(2026, 11, 19), date(2026, 11, 20)


def client(handler: httpx.MockTransport | None = None, **kw: object) -> httpx.Client:
    if handler is None:
        handler = httpx.MockTransport(
            lambda r: httpx.Response(200, text=(FIXTURES / "range_eur.json").read_text())
        )
    return httpx.Client(base_url=BASE_URL, transport=handler)


def test_quotes_parsed_as_decimal() -> None:
    quotes = fetch_ecb_quotes(client(), START, END)
    gbp = next(q for q in quotes if q.quote == "GBP" and q.date == END)
    assert gbp == EcbQuote(END, "GBP", Decimal("0.83415"))
    assert type(gbp.rate) is Decimal
    assert len(quotes) == 6


def test_integer_rate_is_accepted_as_decimal() -> None:
    text = '[{"date": "2026-11-20", "base": "EUR", "quote": "JPY", "rate": 160}]'
    http = client(httpx.MockTransport(lambda r: httpx.Response(200, text=text)))
    assert fetch_ecb_quotes(http, START, END) == [EcbQuote(END, "JPY", Decimal(160))]


def test_request_asks_for_ecb_rates_from_eur() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=[])

    fetch_ecb_quotes(client(httpx.MockTransport(handler)), START, END)
    assert seen[0].method == "GET"
    assert seen[0].url.path == "/v2/rates"
    assert dict(seen[0].url.params) == {
        "from": "2026-11-19",
        "to": "2026-11-20",
        "base": "EUR",
        "providers": "ecb",
    }


def test_http_error_is_provider_unavailable() -> None:
    http = client(httpx.MockTransport(lambda r: httpx.Response(503, text="secret body")))
    with pytest.raises(ConnectorError) as err:
        fetch_ecb_quotes(http, START, END)
    assert err.value.code == "provider_unavailable"
    assert err.value.status == 503
    assert "secret body" not in str(err.value)


def test_transport_error_is_provider_unavailable() -> None:
    def boom(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no route", request=request)

    with pytest.raises(ConnectorError) as err:
        fetch_ecb_quotes(client(httpx.MockTransport(boom)), START, END)
    assert (err.value.code, err.value.status) == ("provider_unavailable", None)


@pytest.mark.parametrize(
    "text",
    [
        "<html>nope</html>",
        '{"date": "2026-11-20"}',
        "[1]",
        '[{"date": "2026-11-20", "quote": "GBP"}]',
        '[{"date": "2026-11-20", "quote": "GBP", "rate": "0.8"}]',
        '[{"date": "2026-11-20", "quote": "GBP", "rate": 0}]',
        '[{"date": "2026-11-20", "quote": "GBP", "rate": -0.8}]',
        '[{"date": "2026-11-20", "quote": "GBP", "rate": NaN}]',
        '[{"date": "yesterday", "quote": "GBP", "rate": 0.8}]',
    ],
)
def test_malformed_body_is_provider_unavailable(text: str) -> None:
    http = client(httpx.MockTransport(lambda r: httpx.Response(200, text=text)))
    with pytest.raises(ConnectorError) as err:
        fetch_ecb_quotes(http, START, END)
    assert err.value.code == "provider_unavailable"


def test_unknown_quote_code_is_skipped_not_fatal() -> None:
    text = (
        '[{"date": "2026-11-20", "quote": "XXZ", "rate": 2.5},'
        ' {"date": "2026-11-20", "quote": "GBP", "rate": 0.8}]'
    )
    http = client(httpx.MockTransport(lambda r: httpx.Response(200, text=text)))
    assert fetch_ecb_quotes(http, START, END) == [EcbQuote(END, "GBP", Decimal("0.8"))]


def test_default_client_points_at_frankfurter() -> None:
    with make_frankfurter_client() as http:
        assert str(http.base_url).startswith("https://api.frankfurter.dev")
