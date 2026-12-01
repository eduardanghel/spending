import datetime as dt
from collections.abc import Callable
from typing import Any

import pytest

from connections.models import Account, BalanceSnapshot, ConnectorType
from insights.models import Budget, ManualValuation, Subscription
from ledger.models import Rule, Transaction, TransferPair, Trip
from ledger.pipeline import StageContext
from ledger.services.trips import tag_trips
from notify.models import Device
from tests.api.conftest import CheckedClient
from tests.factories import (
    AccountFactory,
    BudgetFactory,
    CategoryFactory,
    ResidenceFactory,
    SubscriptionFactory,
    TripFactory,
)

pytestmark = [pytest.mark.django_db, pytest.mark.urls("tests.urlconfs.api")]

MakeTxn = Callable[..., Transaction]


def _patch(client: CheckedClient, txn_id: int, body: dict[str, Any]) -> Any:
    return client.patch(f"/api/v1/transactions/{txn_id}", body, format="json")


def test_patch_category_learns_rule(make_txn: MakeTxn, api_client: CheckedClient) -> None:
    groceries = CategoryFactory.create(name="Synthetic groceries")
    row = make_txn(merchant="Synthetic Mart", category_review=True)
    other = make_txn(merchant="synthetic mart", category_source="rule", flow_kind="spend")

    response = _patch(api_client, row.id, {"category": groceries.id, "apply_to_similar": True})

    assert response.status_code == 200
    assert response.json()["category"] == {"id": groceries.id, "name": "Synthetic groceries"}
    assert response.json()["category_source"] == "manual"
    assert Rule.objects.filter(source="learned", set_category=groceries).exists()
    other.refresh_from_db()
    assert other.category_id == groceries.id


def test_patch_category_unknown_is_400(make_txn: MakeTxn, api_client: CheckedClient) -> None:
    row = make_txn(merchant="Synthetic Mart")
    assert _patch(api_client, row.id, {"category": 999999}).status_code == 400


def test_patch_missing_row_is_404(api_client: CheckedClient) -> None:
    assert _patch(api_client, 999999, {"category": 1}).status_code == 404


def test_patch_trip_locks(make_txn: MakeTxn, api_client: CheckedClient) -> None:
    trip = TripFactory.create(name="Synthetic trip")
    row = make_txn()

    response = _patch(api_client, row.id, {"trip": trip.id})
    assert response.status_code == 200
    assert response.json()["trip"] == {"id": trip.id, "name": "Synthetic trip"}
    row.refresh_from_db()
    assert row.trip_id == trip.id and row.trip_locked

    response = _patch(api_client, row.id, {"trip": None})
    assert response.status_code == 200 and response.json()["trip"] is None
    row.refresh_from_db()
    assert row.trip_id is None and row.trip_locked

    assert _patch(api_client, row.id, {"trip": 999999}).status_code == 400


def test_patch_kind_transfer_requires_pair_with(
    make_txn: MakeTxn, account: Account, api_client: CheckedClient
) -> None:
    second = AccountFactory.create(connection=account.connection, name="Synthetic second current")
    row = make_txn(amount=-5000)
    other = make_txn(amount=5000, account=second)

    assert _patch(api_client, row.id, {"kind": "transfer"}).status_code == 400
    assert Transaction.objects.get(id=row.id).flow_kind != "transfer"

    response = _patch(api_client, row.id, {"kind": "transfer", "pair_with": other.id})
    assert response.status_code == 200
    # The pair decides whether either row counts as spend, so check it, not just the 200.
    pair = TransferPair.objects.get()
    assert (pair.out_txn_id, pair.in_txn_id) == (row.id, other.id)
    assert pair.method == TransferPair.Method.MANUAL
    # The pair gives both legs their transfer kinds at once, so neither the response nor
    # any total waits for the next sync to stop counting a leg as spend or income.
    assert response.json()["flow_kind"] == "transfer"
    assert set(Transaction.objects.values_list("id", "flow_kind")) == {
        (row.id, "transfer"),
        (other.id, "transfer"),
    }


def test_patch_kind_sets_and_locks(make_txn: MakeTxn, api_client: CheckedClient) -> None:
    row = make_txn()
    response = _patch(api_client, row.id, {"kind": "income"})
    assert response.status_code == 200 and response.json()["flow_kind"] == "income"
    assert Transaction.objects.get(id=row.id).flow_kind_locked
    assert _patch(api_client, row.id, {"kind": "nonsense"}).status_code == 400


def test_patch_is_all_or_nothing(make_txn: MakeTxn, api_client: CheckedClient) -> None:
    groceries = CategoryFactory.create(name="Synthetic groceries")
    row = make_txn(merchant="Synthetic Mart")
    response = _patch(api_client, row.id, {"category": groceries.id, "kind": "nonsense"})
    assert response.status_code == 400
    assert Transaction.objects.get(id=row.id).category_id is None


def test_patch_needs_auth(make_txn: MakeTxn, anon_client: CheckedClient) -> None:
    row = make_txn()
    assert _patch(anon_client, row.id, {"kind": "income"}).status_code in (401, 403)


def test_resolve_set_category_204(make_txn: MakeTxn, api_client: CheckedClient) -> None:
    groceries = CategoryFactory.create(name="Synthetic groceries")
    row = make_txn(merchant="Synthetic Mart", category_review=True)
    response = api_client.post(
        f"/api/v1/review/txn:{row.id}/resolve",
        {"action": "set_category", "category_id": groceries.id},
        format="json",
    )
    assert response.status_code == 204
    assert Transaction.objects.get(id=row.id).category_id == groceries.id


def test_resolve_bad_params_400(make_txn: MakeTxn, api_client: CheckedClient) -> None:
    row = make_txn(category_review=True)
    response = api_client.post(
        f"/api/v1/review/txn:{row.id}/resolve", {"action": "set_category"}, format="json"
    )
    assert response.status_code == 400
    empty = api_client.post(f"/api/v1/review/txn:{row.id}/resolve", {}, format="json")
    assert empty.status_code == 400


@pytest.mark.parametrize(
    "extra",
    [
        {"category_id": "CAT"},
        {"category_id": 0},
        {"category_id": 2**63},
        {"category_id": "CAT", "apply_to_similar": "true"},
        {"category_id": "CAT", "kind": "spend"},
    ],
)
def test_resolve_body_fields_stay_strict(
    extra: dict[str, Any], make_txn: MakeTxn, api_client: CheckedClient
) -> None:
    # The schema lists the action parameters, but listing them mustn't loosen the checks:
    # a string id, a "true" string or a key the action doesn't take is still refused.
    # "CAT" stands for a real category: its id as an int, or as a string for the first case.
    groceries = CategoryFactory.create(name="Synthetic groceries")
    body: dict[str, Any] = {"action": "set_category", **extra}
    if body["category_id"] == "CAT":
        body["category_id"] = groceries.id if len(extra) > 1 else str(groceries.id)
    row = make_txn(category_review=True)
    response = api_client.post(f"/api/v1/review/txn:{row.id}/resolve", body, format="json")
    assert response.status_code == 400
    assert Transaction.objects.get(id=row.id).category_id is None


def test_resolve_refuses_transfer_as_a_kind(make_txn: MakeTxn, api_client: CheckedClient) -> None:
    row = make_txn(category_review=True)
    response = api_client.post(
        f"/api/v1/review/txn:{row.id}/resolve",
        {"action": "set_kind", "kind": "transfer"},
        format="json",
    )
    assert response.status_code == 400


def test_resolve_reserved_body_keys_are_400(make_txn: MakeTxn, api_client: CheckedClient) -> None:
    row = make_txn(category_review=True)
    for extra in ({"item_id": "x"}, {"action": "set_kind", "item_id": "x"}):
        body = {"action": "set_kind", "kind": "spend", **extra}
        response = api_client.post(f"/api/v1/review/txn:{row.id}/resolve", body, format="json")
        assert response.status_code == 400


def test_resolve_stale_409(make_txn: MakeTxn, api_client: CheckedClient) -> None:
    groceries = CategoryFactory.create(name="Synthetic groceries")
    row = make_txn(merchant="Synthetic Mart")  # not waiting for a category
    response = api_client.post(
        f"/api/v1/review/txn:{row.id}/resolve",
        {"action": "set_category", "category_id": groceries.id},
        format="json",
    )
    assert response.status_code == 409
    assert (
        api_client.post(
            "/api/v1/review/txn:999999/resolve",
            {"action": "set_kind", "kind": "spend"},
            format="json",
        ).status_code
        == 409
    )


def _budgets(client: CheckedClient, body: dict[str, Any], month: str = "2026-11") -> Any:
    return client.put(f"/api/v1/budgets?month={month}", body, format="json")


def test_put_budgets_upsert_and_delete(api_client: CheckedClient) -> None:
    groceries = CategoryFactory.create(name="Synthetic groceries")
    eating = CategoryFactory.create(name="Synthetic eating out")
    month = dt.date(2026, 11, 1)

    response = _budgets(api_client, {"limits": {str(groceries.id): 40000, str(eating.id): 10000}})
    assert response.status_code == 200
    limits = {line["category"]["id"]: line["limit"] for line in response.json()["lines"]}
    assert limits[groceries.id] == {"amount": 40000, "currency": "GBP", "exponent": 2}
    assert Budget.objects.filter(month=month).count() == 2

    response = _budgets(api_client, {"limits": {str(groceries.id): 45000, str(eating.id): None}})
    assert response.status_code == 200
    rows = {b.category_id: (b.limit, b.currency) for b in Budget.objects.filter(month=month)}
    assert rows == {groceries.id: (45000, "GBP")}


def test_put_budgets_keeps_rolled_forward_limits(api_client: CheckedClient) -> None:
    groceries = CategoryFactory.create(name="Synthetic groceries")
    eating = CategoryFactory.create(name="Synthetic eating out")
    BudgetFactory.create(category=groceries, month=dt.date(2026, 10, 1), limit=100)
    BudgetFactory.create(category=eating, month=dt.date(2026, 10, 1), limit=200)

    assert _budgets(api_client, {"limits": {str(eating.id): 250}}).status_code == 200
    rows = {b.category_id: b.limit for b in Budget.objects.filter(month=dt.date(2026, 11, 1))}
    assert rows == {groceries.id: 100, eating.id: 250}


def test_removing_a_months_last_budget_sticks(api_client: CheckedClient) -> None:
    groceries = CategoryFactory.create(name="Synthetic groceries")
    BudgetFactory.create(category=groceries, month=dt.date(2026, 10, 1), limit=100)

    assert _budgets(api_client, {"limits": {str(groceries.id): None}}).status_code == 200

    for month in ("2026-11", "2026-12"):
        lines = api_client.get("/api/v1/budgets", {"month": month}).json()["lines"]
        assert [line["limit"] for line in lines] == []
    # The earlier month is untouched, and a later edit still works.
    assert Budget.objects.get(month=dt.date(2026, 10, 1)).limit == 100
    assert _budgets(api_client, {"limits": {str(groceries.id): 300}}).status_code == 200
    lines = api_client.get("/api/v1/budgets", {"month": "2026-12"}).json()["lines"]
    assert [line["limit"] for line in lines] == [{"amount": 300, "currency": "GBP", "exponent": 2}]


def test_put_budgets_bad_input_is_400_and_writes_nothing(api_client: CheckedClient) -> None:
    groceries = CategoryFactory.create(name="Synthetic groceries")
    ok = str(groceries.id)
    for limits in ({ok: 100, "999999": 5}, {ok: -1}, {"abc": 5}, {ok: 1.5}, {ok: "x"}):
        assert _budgets(api_client, {"limits": limits}).status_code == 400
    assert _budgets(api_client, {}).status_code == 400
    assert _budgets(api_client, {"limits": {ok: 100}}, month="2026-13").status_code == 400
    assert not Budget.objects.exists()


def _trips_setup(make_txn: MakeTxn) -> None:
    ResidenceFactory.create(country="GB", since=dt.date(2020, 1, 1))
    for day in range(3):
        make_txn(booked_on=dt.date(2026, 10, 1 + day), country="JP", flow_kind="spend")


def test_rename_trip_survives_trips_stage(make_txn: MakeTxn, api_client: CheckedClient) -> None:
    _trips_setup(make_txn)
    today = dt.date(2026, 11, 20)
    tag_trips(StageContext(), today=today)
    trip = Trip.objects.get()

    response = api_client.patch(
        f"/api/v1/trips/{trip.id}", {"name": "  Tokyo hols "}, format="json"
    )
    assert response.status_code == 200
    assert response.json()["name"] == "Tokyo hols"
    trip.refresh_from_db()
    assert trip.name_edited

    tag_trips(StageContext(), today=today)
    assert Trip.objects.get().name == "Tokyo hols"


def test_rename_trip_bad_input(make_txn: MakeTxn, api_client: CheckedClient) -> None:
    trip = TripFactory.create(name="Synthetic trip")
    url = f"/api/v1/trips/{trip.id}"
    for body in ({"name": ""}, {"name": "   "}, {}, {"name": "x" * 101}):
        assert api_client.patch(url, body, format="json").status_code == 400
    assert api_client.patch("/api/v1/trips/999999", {"name": "A"}, format="json").status_code == 404
    trip.refresh_from_db()
    assert trip.name == "Synthetic trip" and not trip.name_edited


def _subscription(**kw: Any) -> Subscription:
    return SubscriptionFactory.create(merchant="Synthetic Stream", **kw)


def test_patch_subscription_status(api_client: CheckedClient) -> None:
    sub = _subscription()
    url = f"/api/v1/subscriptions/{sub.id}"
    response = api_client.patch(url, {"status": "dismissed"}, format="json")
    assert response.status_code == 200 and response.json()["status"] == "dismissed"
    sub.refresh_from_db()
    assert sub.status == "dismissed"
    assert api_client.patch(url, {"status": "active"}, format="json").json()["status"] == "active"
    for bad in ("ended", "new", "nonsense"):
        assert api_client.patch(url, {"status": bad}, format="json").status_code == 400
    assert api_client.patch(url, {}, format="json").status_code == 400
    assert (
        api_client.patch(
            "/api/v1/subscriptions/999999", {"status": "active"}, format="json"
        ).status_code
        == 404
    )


def _account(connector_type: str, name: str) -> Account:
    return AccountFactory.create(
        connection__institution__name=name,
        connection__institution__connector_type=connector_type,
        name=name,
        type="pension",
    )


def test_valuation_creates_and_snapshots(api_client: CheckedClient) -> None:
    account = _account(ConnectorType.MANUAL, "Synthetic Pension")
    body = {"account": account.id, "as_of": "2026-10-31", "amount": 1234500}
    response = api_client.post("/api/v1/valuations", body, format="json")
    assert response.status_code == 201
    assert response.json()["amount"] == {"amount": 1234500, "currency": "GBP", "exponent": 2}
    valuation = ManualValuation.objects.get()
    assert valuation.currency == "GBP"
    assert BalanceSnapshot.objects.get(account=account).amount == 1234500
    # one valuation per account per day
    assert api_client.post("/api/v1/valuations", body, format="json").status_code == 400


def test_valuation_rejects_non_manual_account(api_client: CheckedClient) -> None:
    account = _account(ConnectorType.FILE, "Synthetic Bank")
    body = {"account": account.id, "as_of": "2026-10-31", "amount": 100}
    assert api_client.post("/api/v1/valuations", body, format="json").status_code == 400
    assert not ManualValuation.objects.exists()
    assert not BalanceSnapshot.objects.exists()
    unknown = {"account": 999999, "as_of": "2026-10-31", "amount": 100}
    assert api_client.post("/api/v1/valuations", unknown, format="json").status_code == 400
    manual = _account(ConnectorType.MANUAL, "Synthetic Pension")
    for bad in ({"as_of": "nope"}, {"amount": 1.5}, {"amount": "x"}):
        sent = {"account": manual.id, "as_of": "2026-10-31", "amount": 100, **bad}
        assert api_client.post("/api/v1/valuations", sent, format="json").status_code == 400


TOKEN = "AB" * 32


def test_device_upsert_idempotent(api_client: CheckedClient) -> None:
    first = api_client.post("/api/v1/devices", {"apns_token": TOKEN}, format="json")
    assert first.status_code == 201
    assert TOKEN not in first.content.decode()
    Device.objects.update(is_active=False)

    again = api_client.post("/api/v1/devices", {"apns_token": TOKEN.lower()}, format="json")
    assert again.status_code == 200
    device = Device.objects.get()
    assert device.apns_token == TOKEN.lower() and device.is_active


def test_device_rejects_bad_tokens(api_client: CheckedClient) -> None:
    for token in ("ab" * 31, "ab" * 101, "zz" * 32, "", "ab cd" * 13):
        response = api_client.post("/api/v1/devices", {"apns_token": token}, format="json")
        assert response.status_code == 400
    assert api_client.post("/api/v1/devices", {}, format="json").status_code == 400
    assert not Device.objects.exists()


def test_writes_need_auth(anon_client: CheckedClient) -> None:
    assert anon_client.post(
        "/api/v1/devices", {"apns_token": TOKEN}, format="json"
    ).status_code in (
        401,
        403,
    )
    assert _budgets(anon_client, {"limits": {}}).status_code in (401, 403)


def test_reregister_with_other_environment_updates_it(api_client: CheckedClient) -> None:
    first = api_client.post("/api/v1/devices", {"apns_token": TOKEN}, format="json")
    assert first.status_code == 201
    assert Device.objects.get().environment == "production"
    again = api_client.post(
        "/api/v1/devices", {"apns_token": TOKEN, "environment": "sandbox"}, format="json"
    )
    assert again.status_code == 200
    assert Device.objects.get().environment == "sandbox"


def test_environment_rejects_other_values(api_client: CheckedClient) -> None:
    response = api_client.post(
        "/api/v1/devices", {"apns_token": TOKEN, "environment": "staging"}, format="json"
    )
    assert response.status_code == 400
    assert not Device.objects.exists()
