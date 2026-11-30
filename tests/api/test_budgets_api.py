import datetime as dt

import pytest

from connections.models import Account, Connection, Institution
from insights.models import Budget
from ledger.models import Category, Transaction
from tests.api.conftest import CheckedClient

pytestmark = [pytest.mark.django_db, pytest.mark.urls("tests.urlconfs.api")]

TODAY = dt.date(2026, 11, 20)


@pytest.fixture(autouse=True)
def _today(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("insights.api.views.timezone.localdate", lambda: TODAY)


def _spend(account: Account, n: int, amount: int, cat: Category | None) -> None:
    Transaction.objects.create(
        account=account,
        dedupe_hash=f"b{n}",
        booked_on=dt.date(2026, 11, 5),
        amount=amount,
        currency="GBP",
        amount_reporting=amount,
        reporting_currency="GBP",
        flow_kind="spend",
        status="booked",
        category=cat,
    )


def test_budgets_roll_forward_visible(api_client: CheckedClient) -> None:
    inst = Institution.objects.create(name="Bank", country="GB", connector_type="file")
    conn = Connection.objects.create(institution=inst, status="active")
    account = Account.objects.create(
        connection=conn, external_id="a", name="Main", type="current", currency="GBP"
    )
    food = Category.objects.create(name="B Food")
    fun = Category.objects.create(name="B Fun")
    pubs = Category.objects.create(name="B Pubs", parent=fun)
    gifts = Category.objects.create(name="B Gifts")
    Budget.objects.create(category=food, month=dt.date(2026, 9, 1), limit=10000, currency="GBP")
    _spend(account, 1, -2500, food)
    _spend(account, 2, -700, pubs)
    _spend(account, 3, -900, gifts)
    _spend(account, 4, -100, None)
    Transaction.objects.create(
        account=account,
        dedupe_hash="b5",
        booked_on=dt.date(2026, 11, 6),
        amount=-4000,
        currency="USD",
        flow_kind="spend",
        status="booked",
        category=food,
    )

    Transaction.objects.create(
        account=account,
        dedupe_hash="b6",
        booked_on=dt.date(2026, 11, 7),
        amount=-3000,
        currency="GBP",
        amount_reporting=-3000,
        reporting_currency="GBP",
        flow_kind="spend",
        status="pending",
        category=food,
    )

    body = api_client.get("/api/v1/budgets", {"month": "2026-11"}).json()

    assert body["month"] == "2026-11" and body["currency"] == "GBP"
    # The USD row has no reporting amount and the pending row hasn't booked: each is
    # counted, and left out of every line.
    assert (body["unconverted"], body["pending_excluded"]) == (1, 1)
    gbp = "GBP"
    assert body["lines"] == [
        {
            "category": {"id": food.id, "name": "B Food"},
            "limit": {"amount": 10000, "currency": gbp},
            "spent": {"amount": 2500, "currency": gbp},
            "percent": 25,
            "status": "ok",
        },
        {
            "category": {"id": gifts.id, "name": "B Gifts"},
            "limit": None,
            "spent": {"amount": 900, "currency": gbp},
            "percent": None,
            "status": "unbudgeted",
        },
        {
            "category": {"id": fun.id, "name": "B Fun"},
            "limit": None,
            "spent": {"amount": 700, "currency": gbp},
            "percent": None,
            "status": "unbudgeted",
        },
    ]


def test_budgets_default_month_and_bad_month(api_client: CheckedClient) -> None:
    assert api_client.get("/api/v1/budgets").json()["month"] == "2026-11"
    assert api_client.get("/api/v1/budgets", {"month": "2026-13"}).status_code == 400
