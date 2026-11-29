import datetime as dt
from collections.abc import Callable
from decimal import Decimal
from typing import Any

import pytest

from connections.models import Account, Connection, Institution
from ledger.models import Category, Transaction, Trip
from tests.api.conftest import CheckedClient

pytestmark = [pytest.mark.django_db, pytest.mark.urls("tests.urlconfs.api")]

URL = "/api/v1/transactions"
Make = Callable[..., Transaction]


def _walk(client: CheckedClient, query: str = "") -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    url: str | None = f"{URL}?{query}"
    while url:
        body = client.get(url).json()
        rows += body["results"]
        url = body["next"]
    return rows


def test_item_shape(api_client: CheckedClient, make_txn: Make, account: Account) -> None:
    cat = Category.objects.create(name="Food")
    trip = Trip.objects.create(name="Rome", start=dt.date(2026, 11, 1))
    txn = make_txn(
        merchant="Cafe",
        description="secret reference",
        category=cat,
        category_source="rule",
        trip=trip,
        flow_kind="spend",
        amount=-1000,
        amount_reporting=-1000,
        reporting_currency="GBP",
    )
    item = api_client.get(URL).json()["results"][0]
    assert item == {
        "id": txn.pk,
        "booked_on": "2026-11-01",
        "merchant": "Cafe",
        "amount": {"amount": -1000, "currency": "GBP"},
        "amount_reporting": {"amount": -1000, "currency": "GBP"},
        "original": None,
        "fx_rate": None,
        "fx_source": "",
        "flow_kind": "spend",
        "category": {"id": cat.pk, "name": "Food"},
        "category_source": "rule",
        "trip": {"id": trip.pk, "name": "Rome"},
        "account": {"id": account.pk, "name": "Synthetic current"},
        "status": "booked",
        "needs_review": False,
    }


def test_nulls_and_review_badge(api_client: CheckedClient, make_txn: Make) -> None:
    make_txn(category_review=True)
    item = api_client.get(URL).json()["results"][0]
    assert item["category"] is None and item["trip"] is None
    assert item["amount_reporting"] is None
    assert item["needs_review"] is True


def test_cursor_pages_are_stable_with_equal_dates(
    api_client: CheckedClient, make_txn: Make
) -> None:
    same = [make_txn(booked_on=dt.date(2026, 11, 10)) for _ in range(7)]
    older = [make_txn(booked_on=dt.date(2026, 11, 2)) for _ in range(2)]
    newer = make_txn(booked_on=dt.date(2026, 11, 12))
    expected = [newer, *reversed(same), *reversed(older)]

    assert [r["id"] for r in _walk(api_client, "limit=3")] == [t.pk for t in expected]

    # A row with an older key arrives after page one; nothing is repeated or dropped.
    first = api_client.get(f"{URL}?limit=3").json()
    late = make_txn(booked_on=dt.date(2026, 10, 1))
    seen = [r["id"] for r in first["results"]]
    url = first["next"]
    while url:
        body = api_client.get(url).json()
        seen += [r["id"] for r in body["results"]]
        url = body["next"]
    assert seen == [t.pk for t in expected] + [late.pk]
    assert len(seen) == len(set(seen))


def test_filters_and(api_client: CheckedClient, make_txn: Make, account: Account) -> None:
    other = Account.objects.create(
        connection=Connection.objects.create(
            institution=Institution.objects.create(name="B2", connector_type="manual")
        ),
        external_id="x",
        name="Other",
        type="current",
        currency="GBP",
    )
    parent = Category.objects.create(name="Eating")
    child = Category.objects.create(name="Cafes", parent=parent)
    unrelated = Category.objects.create(name="Fuel")
    trip = Trip.objects.create(name="Rome", start=dt.date(2026, 11, 1))
    a = make_txn(category=parent, trip=trip)
    b = make_txn(category=child, trip=trip, account=other)
    c = make_txn(category=child)
    d = make_txn(category=unrelated, trip=trip)
    e = make_txn()

    def ids(query: str) -> set[int]:
        return {r["id"] for r in _walk(api_client, query)}

    assert ids("") == {a.pk, b.pk, c.pk, d.pk, e.pk}
    assert ids(f"category={parent.pk}") == {a.pk, b.pk, c.pk}
    assert ids(f"category={child.pk}") == {b.pk, c.pk}
    assert ids(f"account={other.pk}") == {b.pk}
    assert ids(f"trip={trip.pk}") == {a.pk, b.pk, d.pk}
    assert ids(f"category={parent.pk}&trip={trip.pk}") == {a.pk, b.pk}
    assert ids(f"category={child.pk}&account={account.pk}") == {c.pk}
    assert ids(f"category={parent.pk}&account={other.pk}&trip={trip.pk}") == {b.pk}
    assert ids(f"category={unrelated.pk}&account={other.pk}") == set()


def test_q_matches_merchant_or_description_case_insensitive(
    api_client: CheckedClient, make_txn: Make
) -> None:
    a = make_txn(merchant="Blue Bottle Coffee")
    b = make_txn(merchant="Shop", description="monthly COFFEE beans")
    make_txn(merchant="Fuel")

    def ids(q: str) -> set[int]:
        return {r["id"] for r in api_client.get(URL, {"q": q}).json()["results"]}

    assert ids("coffee") == {a.pk, b.pk}
    assert ids("BOTTLE") == {a.pk}
    assert ids("  coffee  ") == {a.pk, b.pk}
    assert len(ids("   ")) == 3
    assert "description" not in api_client.get(URL, {"q": "beans"}).json()["results"][0]


def test_fx_rate_is_string(api_client: CheckedClient, make_txn: Make) -> None:
    make_txn(
        currency="EUR",
        amount=-500,
        amount_reporting=-426,
        reporting_currency="GBP",
        original_amount=-550,
        original_currency="USD",
        fx_rate=Decimal("1.1734"),
        fx_source="ecb",
    )
    response = api_client.get(URL)
    assert '"fx_rate":"1.1734000000"' in response.content.decode().replace(" ", "")
    item = response.json()["results"][0]
    assert item["fx_rate"] == "1.1734000000"
    assert item["original"] == {"amount": -550, "currency": "USD"}


@pytest.mark.parametrize(
    "query",
    [
        "category=abc",
        "category=0",
        "category=-1",
        "account=1.5",
        "trip=x",
        "q=" + "a" * 101,
        "limit=0",
        "limit=x",
    ],
)
def test_bad_params_are_400(api_client: CheckedClient, query: str) -> None:
    assert api_client.get(f"{URL}?{query}").status_code == 400


def test_q_at_limit_is_fine(api_client: CheckedClient) -> None:
    assert api_client.get(f"{URL}?q=" + "a" * 100).status_code == 200


@pytest.mark.parametrize(
    "cursor",
    [
        "not-base64!!",
        "Zm9v",  # "foo": no separator
        "MjAyNi0xMS0wMXw5OTk5OTk5OTk5OTk5OTk5OTk5OTk5OTk5OTk5OTk=",  # 2026-11-01|999...(30)
        "MjAyNi0xMS0wMXwtMQ==",  # negative id
        "OTk5OS05OS05OXwx",  # impossible date
    ],
)
def test_bad_cursors_are_client_errors(api_client: CheckedClient, cursor: str) -> None:
    status = api_client.get(f"{URL}?cursor={cursor}").status_code
    assert 400 <= status < 500


def test_overflowing_cursor_id(api_client: CheckedClient) -> None:
    import base64

    cursor = base64.urlsafe_b64encode(f"2026-11-01|{'9' * 30}".encode()).decode()
    assert 400 <= api_client.get(URL, {"cursor": cursor}).status_code < 500
