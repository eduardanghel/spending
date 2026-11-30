import datetime as dt
from collections.abc import Callable
from typing import Any
from unittest.mock import patch
from urllib.parse import urlparse

import pytest

from insights import selectors
from insights.models import Subscription
from insights.selectors import review_count, review_items
from ledger.models import Transaction
from tests.api.conftest import CheckedClient

pytestmark = [pytest.mark.django_db, pytest.mark.urls("tests.urlconfs.api")]

MakeTxn = Callable[..., Transaction]


def _sub(merchant: str, last_seen: dt.date) -> Subscription:
    return Subscription.objects.create(
        merchant=merchant,
        interval_days=30,
        typical_amount=999,
        currency="GBP",
        last_seen=last_seen,
        status=Subscription.Status.NEW,
    )


def _setup(make_txn: MakeTxn) -> None:
    make_txn(
        booked_on=dt.date(2026, 11, 8),
        amount=-10000,
        review_reason="transfer_unmatched",
        needs_review=True,
        flow_kind="spend",
        merchant="Synthetic Mover",
    )
    _sub("streamco", dt.date(2026, 11, 6))
    _sub("gym club", dt.date(2026, 11, 4))


def test_review_lists_items_and_count(make_txn: MakeTxn, api_client: CheckedClient) -> None:
    _setup(make_txn)
    expected = review_items()
    assert len(expected) == 3

    body = api_client.get("/api/v1/review").json()

    assert body["count"] == review_count() == 3
    assert body["next"] is None
    assert [r["id"] for r in body["results"]] == [i.id for i in expected]
    first = body["results"][0]
    assert first["kind"] == "transfer_unmatched"
    assert first["created"] == "2026-11-08"
    assert first["amount"] == {"amount": -10000, "currency": "GBP"}
    assert first["merchant"] == "Synthetic Mover"
    assert first["subscription_id"] is None and first["confidence"] is None
    assert body["results"][1]["subscription_id"] is not None
    assert body["results"][1]["amount"] == {"amount": -999, "currency": "GBP"}

    page1 = api_client.get("/api/v1/review", {"limit": 2}).json()
    assert [r["id"] for r in page1["results"]] == [i.id for i in expected[:2]]
    assert page1["count"] == 3
    url = urlparse(page1["next"])
    assert url.path == "/api/v1/review" and "limit=2" in url.query
    page2 = api_client.get(page1["next"]).json()
    assert [r["id"] for r in page2["results"]] == [expected[2].id]
    assert page2["next"] is None

    assert api_client.get("/api/v1/review", {"cursor": "nonsense"}).status_code == 400
    assert api_client.get("/api/v1/review", {"cursor": "2026-11-01|bad:1"}).status_code == 400


@pytest.mark.parametrize("limit", ["0", "-1", "abc"])
def test_review_bad_limit_is_400(limit: str, api_client: CheckedClient) -> None:
    assert api_client.get("/api/v1/review", {"limit": limit}).status_code == 400


def test_review_limit_is_capped(api_client: CheckedClient) -> None:
    Subscription.objects.bulk_create(
        Subscription(
            merchant=f"cap{n}",
            interval_days=30,
            typical_amount=100,
            currency="GBP",
            last_seen=dt.date(2026, 11, 1),
            status=Subscription.Status.NEW,
        )
        for n in range(105)
    )
    body: dict[str, Any] = api_client.get("/api/v1/review", {"limit": 1000}).json()
    assert len(body["results"]) == 100
    assert body["next"] is not None and body["count"] == 105


def test_review_items_carry_reporting_amounts(make_txn: MakeTxn, api_client: CheckedClient) -> None:
    from decimal import Decimal

    from django.utils import timezone

    from ledger.models import FxRate

    today = timezone.localdate()
    FxRate.objects.create(date=today, currency="EUR", quote_currency="GBP", rate=Decimal("0.85"))
    make_txn(
        booked_on=dt.date(2026, 11, 8),
        amount=-1000,
        currency="EUR",
        amount_reporting=-861,
        reporting_currency="GBP",
        fx_rate=Decimal("0.861"),
        fx_source="ecb",
        review_reason="transfer_unmatched",
        needs_review=True,
        flow_kind="spend",
    )
    Subscription.objects.create(
        merchant="away",
        interval_days=30,
        typical_amount=1250,
        currency="EUR",
        last_seen=dt.date(2026, 11, 7),
        status=Subscription.Status.NEW,
    )
    Subscription.objects.create(
        merchant="francs",
        interval_days=30,
        typical_amount=900,
        currency="CHF",
        last_seen=dt.date(2026, 11, 6),
        status=Subscription.Status.NEW,
    )

    body = api_client.get("/api/v1/review").json()

    txn, sub, chf = body["results"]
    assert txn["amount"] == {"amount": -1000, "currency": "EUR"}
    assert txn["amount_reporting"] == {"amount": -861, "currency": "GBP"}
    assert sub["amount"] == {"amount": -1250, "currency": "EUR"}
    assert sub["amount_reporting"] == {"amount": -1062, "currency": "GBP"}
    assert chf["amount_reporting"] is None
    assert body["unconverted"] == 1


def _waiting_rows(make_txn: MakeTxn, n: int, *, converted: int) -> None:
    """`n` rows waiting for a transfer decision, the first `converted` with a GBP amount."""
    for i in range(n):
        reporting: dict[str, Any] = (
            {"amount_reporting": -100 - i, "reporting_currency": "GBP"} if i < converted else {}
        )
        make_txn(
            booked_on=dt.date(2026, 11, 1) + dt.timedelta(days=i % 20),
            amount=-100 - i,
            review_reason="transfer_unmatched",
            needs_review=True,
            flow_kind="spend",
            **reporting,
        )


def test_review_count_and_unconverted_match_the_pages(
    make_txn: MakeTxn, api_client: CheckedClient
) -> None:
    _waiting_rows(make_txn, 7, converted=3)
    _sub("streamco", dt.date(2026, 11, 6))

    body: dict[str, Any] = api_client.get("/api/v1/review", {"limit": 3}).json()
    counts = {(body["count"], body["unconverted"])}
    seen = list(body["results"])
    while body["next"]:
        link = urlparse(body["next"])
        body = api_client.get(f"{link.path}?{link.query}").json()
        counts.add((body["count"], body["unconverted"]))
        seen += body["results"]

    assert len({r["id"] for r in seen}) == len(seen) == 8
    unconverted = sum(1 for r in seen if r["amount_reporting"] is None)
    assert counts == {(8, unconverted)}
    assert unconverted == 4


def test_review_reads_the_inbox_once_so_a_row_arriving_mid_request_cant_skew_it(
    make_txn: MakeTxn, api_client: CheckedClient
) -> None:
    # A row that starts waiting while the request runs must not show up in `count` or
    # `unconverted` without also being on the page, or the numbers disagree.
    _waiting_rows(make_txn, 2, converted=1)
    real = selectors._all_review_items
    calls = 0

    def then_a_row_arrives(today: dt.date) -> list[selectors.ReviewItem]:
        nonlocal calls
        calls += 1
        items = real(today)
        _waiting_rows(make_txn, 1, converted=0)
        return items

    with patch.object(selectors, "_all_review_items", then_a_row_arrives):
        body: dict[str, Any] = api_client.get("/api/v1/review").json()

    assert calls == 1
    assert len(body["results"]) == 2
    assert (body["count"], body["unconverted"]) == (2, 1)
