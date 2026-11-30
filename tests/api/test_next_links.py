"""`next` links come from the api's fixed base URL, never from the Host the request named."""

import datetime as dt
from collections.abc import Callable
from urllib.parse import parse_qs, urlparse

import pytest
from django.test import override_settings

from ledger.models import Transaction
from tests.api.conftest import CheckedClient

pytestmark = [pytest.mark.django_db, pytest.mark.urls("tests.urlconfs.api")]

HOST = "api-123.europe-west2.run.app"
BASE = f"https://{HOST}"
Make = Callable[..., Transaction]


def _two_pages(make_txn: Make) -> None:
    for n in range(3):
        make_txn(
            booked_on=dt.date(2026, 11, 1 + n),
            amount=-100,
            needs_review=True,
            review_reason="transfer_unmatched",
            flow_kind="spend",
        )


@pytest.mark.parametrize("path", ["/api/v1/transactions", "/api/v1/review"])
@pytest.mark.parametrize("host", [HOST, f"{HOST}:8080", f"{HOST}:443"])
def test_next_ignores_the_requests_host_port_and_scheme(
    api_client: CheckedClient, make_txn: Make, path: str, host: str
) -> None:
    # No X-Forwarded-Proto, so the request itself looks like plain http on that port.
    _two_pages(make_txn)
    with override_settings(API_BASE_URL=BASE, ALLOWED_HOSTS=[HOST]):
        body = api_client.get(f"{path}?limit=2", HTTP_HOST=host).json()
    link = urlparse(body["next"])
    assert (link.scheme, link.netloc, link.path) == ("https", HOST, path)
    query = parse_qs(link.query)
    assert query["limit"] == ["2"] and query["cursor"]


def test_next_keeps_every_query_parameter(api_client: CheckedClient, make_txn: Make) -> None:
    _two_pages(make_txn)
    with override_settings(API_BASE_URL=BASE, ALLOWED_HOSTS=[HOST]):
        body = api_client.get(
            "/api/v1/transactions?limit=2&needs_review=true", HTTP_HOST=f"{HOST}:8080"
        ).json()
        assert body["next"].startswith(f"{BASE}/api/v1/transactions?")
        query = parse_qs(urlparse(body["next"]).query)
        assert query["limit"] == ["2"] and query["needs_review"] == ["true"]
        # The link works as it is, and the page after it has none.
        last = api_client.get(body["next"], HTTP_HOST=HOST).json()
    assert len(last["results"]) == 1 and last["next"] is None


def test_without_a_base_url_next_follows_the_request(
    api_client: CheckedClient, make_txn: Make
) -> None:
    # Local dev: runserver answers on whatever host and port it was started with.
    _two_pages(make_txn)
    with override_settings(API_BASE_URL=""):
        body = api_client.get("/api/v1/transactions?limit=2", HTTP_HOST="localhost:8000").json()
    assert body["next"].startswith("http://localhost:8000/api/v1/transactions?")
