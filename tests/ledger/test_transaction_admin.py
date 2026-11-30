"""Edits Eddie makes to a row in the admin lock it, so the next sync keeps them (spec S4.12)."""

from datetime import date
from typing import Any

import pytest
from django.contrib.admin.sites import site
from django.contrib.auth import get_user_model
from django.forms.models import model_to_dict
from django.test import RequestFactory

from connections.models import Account, Connection, Institution
from ledger.admin import TransactionAdmin
from ledger.models import FlowKind, Transaction, Trip

pytestmark = pytest.mark.django_db

SEP = date(2026, 9, 1)


@pytest.fixture
def row() -> Transaction:
    institution = Institution.objects.create(
        name="Synthetic Bank", country="GB", connector_type="banksync"
    )
    conn = Connection.objects.create(institution=institution, status="active")
    account = Account.objects.create(
        connection=conn, external_id="acc_1", name="Synthetic", type="current", currency="GBP"
    )
    return Transaction.objects.create(
        account=account,
        dedupe_hash="h-admin",
        booked_on=SEP,
        amount=-1000,
        currency="GBP",
        merchant="Synthetic Shop",
        country="JP",
        flow_kind=FlowKind.SPEND,
        status="booked",
    )


def _save(row: Transaction, **changes: Any) -> Transaction:
    """Save `row` through the real admin change form, as the change view does."""
    request = RequestFactory().post("/")
    request.user = get_user_model()(username="staff", is_staff=True, is_superuser=True)
    admin = TransactionAdmin(Transaction, site)
    form_class = admin.get_form(request, row, change=True)
    initial = model_to_dict(row, fields=form_class.base_fields)
    data = {k: ("" if v is None else v) for k, v in initial.items()}
    data.update(changes)
    data = {k: v for k, v in data.items() if v is not False}  # an unticked box isn't posted
    form = form_class(data, instance=row)
    assert form.is_valid(), form.errors
    obj = form.save(commit=False)
    admin.save_model(request, obj, form, change=True)
    return Transaction.objects.get(id=row.id)


def test_changing_trip_locks_it(row: Transaction) -> None:
    trip = Trip.objects.create(name="By hand", start=SEP, source="manual")
    saved = _save(row, trip=trip.id)
    assert (saved.trip_id, saved.trip_locked, saved.flow_kind_locked) == (trip.id, True, False)


def test_clearing_trip_locks_it(row: Transaction) -> None:
    trip = Trip.objects.create(name="Auto", start=SEP, source="auto")
    Transaction.objects.filter(id=row.id).update(trip=trip)
    row.refresh_from_db()
    saved = _save(row, trip="")
    assert (saved.trip_id, saved.trip_locked) == (None, True)


def test_changing_flow_kind_locks_it(row: Transaction) -> None:
    saved = _save(row, flow_kind=FlowKind.INCOME)
    assert (saved.flow_kind, saved.flow_kind_locked, saved.trip_locked) == (
        FlowKind.INCOME,
        True,
        False,
    )


def test_other_edits_leave_locks_alone(row: Transaction) -> None:
    saved = _save(row, merchant="Renamed Shop")
    assert (saved.trip_locked, saved.flow_kind_locked) == (False, False)
    Transaction.objects.filter(id=row.id).update(trip_locked=True, flow_kind_locked=True)
    row.refresh_from_db()
    saved = _save(row, merchant="Renamed Again")
    assert (saved.trip_locked, saved.flow_kind_locked) == (True, True)


def test_unticking_the_lock_in_the_same_save_wins(row: Transaction) -> None:
    Transaction.objects.filter(id=row.id).update(trip_locked=True, flow_kind_locked=True)
    row.refresh_from_db()
    trip = Trip.objects.create(name="By hand", start=SEP, source="manual")
    saved = _save(
        row, trip=trip.id, flow_kind=FlowKind.INCOME, trip_locked=False, flow_kind_locked=False
    )
    assert (saved.trip_id, saved.flow_kind) == (trip.id, FlowKind.INCOME)
    assert (saved.trip_locked, saved.flow_kind_locked) == (False, False)


def test_trip_and_kind_edits_go_through_the_review_services(
    row: Transaction, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ledger.services import review

    calls: list[tuple[str, object]] = []
    real_trip, real_kind = review.set_trip, review.set_kind

    def set_trip(txn_id: int, trip_id: int | None) -> None:
        calls.append(("set_trip", trip_id))
        real_trip(txn_id, trip_id)

    def set_kind(txn_id: int, kind: str, *, require_pending: bool = True) -> None:
        calls.append(("set_kind", (kind, require_pending)))
        real_kind(txn_id, kind, require_pending=require_pending)

    monkeypatch.setattr(review, "set_trip", set_trip)
    monkeypatch.setattr(review, "set_kind", set_kind)
    trip = Trip.objects.create(name="By hand", start=SEP, source="manual")
    saved = _save(row, trip=trip.id, flow_kind=FlowKind.FEE)
    assert calls == [("set_trip", trip.id), ("set_kind", (FlowKind.FEE, False))]
    assert (saved.trip_id, saved.trip_locked) == (trip.id, True)
    assert (saved.flow_kind, saved.flow_kind_locked) == (FlowKind.FEE, True)

    calls.clear()
    _save(saved, merchant="Renamed Shop")
    assert calls == []


def test_kind_set_by_hand_resolves_the_transfer_item_as_in_the_api(row: Transaction) -> None:
    Transaction.objects.filter(id=row.id).update(
        review_reason="transfer_unmatched", needs_review=True
    )
    row.refresh_from_db()
    saved = _save(row, flow_kind=FlowKind.INCOME)
    assert (saved.review_reason, saved.needs_review) == ("", False)


def test_choosing_transfer_by_hand_is_refused(row: Transaction) -> None:
    request = RequestFactory().post("/")
    request.user = get_user_model()(username="staff", is_staff=True, is_superuser=True)
    admin = TransactionAdmin(Transaction, site)
    form_class = admin.get_form(request, row, change=True)
    initial = model_to_dict(row, fields=form_class.base_fields)
    data = {k: ("" if v is None else v) for k, v in initial.items() if v is not False}
    form = form_class({**data, "flow_kind": FlowKind.TRANSFER}, instance=row)
    assert not form.is_valid()
    assert "flow_kind" in form.errors
    # A row the pairing already made a transfer can still be saved untouched.
    Transaction.objects.filter(id=row.id).update(flow_kind=FlowKind.TRANSFER)
    row.refresh_from_db()
    form = form_class({**data, "flow_kind": FlowKind.TRANSFER}, instance=row)
    assert form.is_valid(), form.errors
