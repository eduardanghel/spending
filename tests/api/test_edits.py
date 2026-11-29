import datetime as dt
from collections.abc import Callable
from typing import Any

import pytest

from connections.models import Account
from ledger.models import Category, Rule, Transaction, Trip
from tests.api.conftest import CheckedClient

pytestmark = [pytest.mark.django_db, pytest.mark.urls("tests.urlconfs.api")]

MakeTxn = Callable[..., Transaction]


def _patch(client: CheckedClient, txn_id: int, body: dict[str, Any]) -> Any:
    return client.patch(f"/api/v1/transactions/{txn_id}", body, format="json")


def test_patch_category_learns_rule(make_txn: MakeTxn, api_client: CheckedClient) -> None:
    groceries = Category.objects.create(name="Synthetic groceries")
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
    trip = Trip.objects.create(name="Synthetic trip", start=dt.date(2026, 11, 1))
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
    second = Account.objects.create(
        connection=account.connection,
        external_id="acc-2",
        name="Synthetic savings",
        type="savings",
        currency="GBP",
    )
    row = make_txn(amount=-5000)
    other = make_txn(amount=5000, account=second)

    assert _patch(api_client, row.id, {"kind": "transfer"}).status_code == 400
    assert Transaction.objects.get(id=row.id).flow_kind != "transfer"

    response = _patch(api_client, row.id, {"kind": "transfer", "pair_with": other.id})
    assert response.status_code == 200


def test_patch_kind_sets_and_locks(make_txn: MakeTxn, api_client: CheckedClient) -> None:
    row = make_txn()
    response = _patch(api_client, row.id, {"kind": "income"})
    assert response.status_code == 200 and response.json()["flow_kind"] == "income"
    assert Transaction.objects.get(id=row.id).flow_kind_locked
    assert _patch(api_client, row.id, {"kind": "nonsense"}).status_code == 400


def test_patch_is_all_or_nothing(make_txn: MakeTxn, api_client: CheckedClient) -> None:
    groceries = Category.objects.create(name="Synthetic groceries")
    row = make_txn(merchant="Synthetic Mart")
    response = _patch(api_client, row.id, {"category": groceries.id, "kind": "nonsense"})
    assert response.status_code == 400
    assert Transaction.objects.get(id=row.id).category_id is None


def test_patch_needs_auth(make_txn: MakeTxn, anon_client: CheckedClient) -> None:
    row = make_txn()
    assert _patch(anon_client, row.id, {"kind": "income"}).status_code in (401, 403)


def test_resolve_set_category_204(make_txn: MakeTxn, api_client: CheckedClient) -> None:
    groceries = Category.objects.create(name="Synthetic groceries")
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


def test_resolve_reserved_body_keys_are_400(make_txn: MakeTxn, api_client: CheckedClient) -> None:
    row = make_txn(category_review=True)
    for extra in ({"item_id": "x"}, {"action": "set_kind", "item_id": "x"}):
        body = {"action": "set_kind", "kind": "spend", **extra}
        response = api_client.post(f"/api/v1/review/txn:{row.id}/resolve", body, format="json")
        assert response.status_code == 400


def test_resolve_stale_409(make_txn: MakeTxn, api_client: CheckedClient) -> None:
    groceries = Category.objects.create(name="Synthetic groceries")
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
