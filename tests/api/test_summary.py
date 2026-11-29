import datetime as dt
from typing import Any

import pytest

from connections.models import Account, Connection, Institution
from insights.models import Budget, Subscription
from insights.selectors import month_summary, review_count
from ledger.models import Category, Transaction
from tests.api.conftest import CheckedClient

pytestmark = [pytest.mark.django_db, pytest.mark.urls("tests.urlconfs.api")]

TODAY = dt.date(2026, 11, 20)
MONTH = dt.date(2026, 11, 1)
_n = 0


@pytest.fixture(autouse=True)
def _today(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("insights.api.views.timezone.localdate", lambda: TODAY)


@pytest.fixture
def account() -> Account:
    inst = Institution.objects.create(name="Bank", country="GB", connector_type="file")
    conn = Connection.objects.create(institution=inst, status="active")
    return Account.objects.create(
        connection=conn, external_id="a", name="Main", type="current", currency="GBP"
    )


def _txn(
    account: Account, amount: int, cat: Category | None, kind: str = "spend", **kw: Any
) -> None:
    global _n
    _n += 1
    Transaction.objects.create(
        account=account,
        dedupe_hash=f"s{_n}",
        booked_on=kw.pop("on", dt.date(2026, 11, 5)),
        amount=amount,
        currency="GBP",
        amount_reporting=amount,
        reporting_currency="GBP",
        flow_kind=kind,
        status="booked",
        category=cat,
        **kw,
    )


def _cat(name: str, parent: Category | None = None) -> Category:
    return Category.objects.create(name=name, parent=parent)


def _money(amount: int) -> dict[str, Any]:
    return {"amount": amount, "currency": "GBP"}


def test_summary_equals_selector(account: Account, api_client: CheckedClient) -> None:
    food, fun = _cat("T Food"), _cat("T Fun")
    _txn(account, -4000, food)
    _txn(account, -1500, fun)
    _txn(account, -300, None)
    _txn(account, 200000, None, kind="income")
    _txn(account, -9000, None, kind="transfer")
    _txn(account, -100, food, category_review=True)
    _txn(account, -100, food, on=dt.date(2026, 10, 3))
    Budget.objects.create(category=food, month=MONTH, limit=10000, currency="GBP")
    Subscription.objects.create(
        merchant="M", interval_days=30, typical_amount=500, currency="GBP", last_seen=TODAY
    )

    body = api_client.get("/api/v1/summary", {"month": "2026-11"}).json()

    s = month_summary(MONTH, today=TODAY)
    names = {food.id: food.name, fun.id: fun.name, None: "Uncategorised"}
    assert s.totals.spend > 0 and s.budgets and s.top_categories
    assert body == {
        "month": "2026-11",
        "currency": s.currency,
        "spend": _money(s.totals.spend),
        "income": _money(s.totals.income),
        "previous_spend_to_date": _money(s.previous_spend_to_date),
        "moved": {k: _money(v) for k, v in s.totals.moved.items()},
        "top_categories": [
            {"id": cid, "name": names[cid], "spend": _money(v)} for cid, v in s.top_categories
        ],
        "budgets": [
            {
                "category": {"id": b.category_id, "name": names[b.category_id]},
                "limit": {"amount": b.limit, "currency": b.currency},
                "spent": _money(b.spent),
                "percent": b.percent,
                "status": b.status,
            }
            for b in s.budgets
        ],
        "unconverted": s.totals.unconverted,
        "pending_excluded": s.totals.pending_excluded,
        "uncategorised": s.uncategorised,
        "review_count": review_count(),
    }
    assert body["review_count"] == 2
    assert api_client.get("/api/v1/summary").json() == body


def test_review_count_ignores_dismissed(account: Account, db: None) -> None:
    def sub(**kw: Any) -> None:
        Subscription.objects.create(
            merchant=f"M{Subscription.objects.count()}",
            interval_days=30,
            typical_amount=1,
            currency="GBP",
            last_seen=TODAY,
            **kw,
        )

    sub(status="new")
    sub(status="active", price_rise_pending=True)
    sub(status="active")
    sub(status="dismissed", price_rise_pending=True)
    _txn(account, -1, None, review_reason="odd")
    _txn(account, -1, None)
    assert review_count() == 3


@pytest.mark.parametrize(
    "month", ["2026-13", "2026-1", "nov", "2026-11-01", "2026-00", "", "0001-01", "9999-12"]
)
def test_summary_bad_month_400(api_client: CheckedClient, month: str) -> None:
    response = api_client.get("/api/v1/summary", {"month": month})
    assert response.status_code == 400
    assert "detail" in response.json()


def _spend_in(account: Account, names: list[tuple[str, int]]) -> dict[str, Category]:
    cats = {n: _cat(n) for n, _ in names}
    for n, amount in names:
        _txn(account, -amount, cats[n])
    return cats


def test_widget_top_three(account: Account, api_client: CheckedClient) -> None:
    cats = _spend_in(
        account, [("W1", 100), ("W2", 4000), ("W3", 3000), ("W4", 2000), ("W5", 900), ("W6", 5)]
    )
    _txn(account, -999, None)
    body = api_client.get("/api/v1/widget").json()
    s = month_summary(MONTH, today=TODAY)
    assert body["month_spend"] == _money(s.totals.spend)
    assert len(body["top_categories"]) == 3
    assert [c["id"] for c in body["top_categories"]] == [cid for cid, _ in s.top_categories[:3]]
    assert [c["name"] for c in body["top_categories"]] == ["W2", "W3", "W4"]
    assert body["top_categories"][0] == {"id": cats["W2"].id, "name": "W2", "spend": _money(4000)}
    assert body["budget_percent"] is None


def test_widget_budget_percent_rounds_down(account: Account, api_client: CheckedClient) -> None:
    cats = _spend_in(account, [("P1", 7999)])
    Budget.objects.create(category=cats["P1"], month=MONTH, limit=10000, currency="GBP")
    assert api_client.get("/api/v1/widget").json()["budget_percent"] == 79


def test_widget_parent_and_child_budget_not_double_counted(
    account: Account, api_client: CheckedClient
) -> None:
    parent = _cat("Pa")
    child = _cat("Ch", parent)
    other = _cat("Ot")
    _txn(account, -3000, child)
    _txn(account, -1000, other)
    for cat, limit in ((parent, 6000), (child, 5000), (other, 2000)):
        Budget.objects.create(category=cat, month=MONTH, limit=limit, currency="GBP")
    # Spend 4000 over parent 6000 + other 2000; the child's 5000 sits inside the parent's.
    assert api_client.get("/api/v1/widget").json()["budget_percent"] == 50


def test_widget_foreign_currency_budget_is_ignored(
    account: Account, api_client: CheckedClient
) -> None:
    cats = _spend_in(account, [("F1", 1000)])
    Budget.objects.create(category=cats["F1"], month=MONTH, limit=500, currency="EUR")
    assert api_client.get("/api/v1/widget").json()["budget_percent"] is None


def test_widget_mismatched_parent_does_not_hide_child(
    account: Account, api_client: CheckedClient
) -> None:
    parent = _cat("Mp")
    child = _cat("Mc", parent)
    _txn(account, -2500, child)
    Budget.objects.create(category=parent, month=MONTH, limit=9000, currency="EUR")
    Budget.objects.create(category=child, month=MONTH, limit=5000, currency="GBP")
    assert api_client.get("/api/v1/widget").json()["budget_percent"] == 50


def test_moved_kinds_go_through_the_money_field() -> None:
    from insights.api.serializers import SummarySerializer
    from spending.api import MoneyField, MoneyMapField

    moved = SummarySerializer().fields["moved"]
    assert isinstance(moved, MoneyMapField)
    assert isinstance(moved.child, MoneyField)
