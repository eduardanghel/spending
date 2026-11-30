"""Edits Eddie makes to a row in the admin lock it, so the next sync keeps them (spec S4.12)."""

from datetime import date
from typing import Any

import pytest
from django.contrib.admin.sites import site
from django.contrib.auth import get_user_model
from django.forms.models import model_to_dict
from django.test import Client, RequestFactory

from ledger.admin import TransactionAdmin
from ledger.models import FlowKind, Transaction, Trip
from ledger.services import review
from tests.acceptance.admin_forms import form_values, page_messages
from tests.factories import (
    CategoryFactory,
    TransactionFactory,
    TripFactory,
    UserFactory,
)

pytestmark = pytest.mark.django_db

SEP = date(2026, 9, 1)


@pytest.fixture
def row() -> Transaction:
    return TransactionFactory.create(
        booked_on=SEP,
        amount=-1000,
        currency="GBP",
        merchant="Synthetic Shop",
        country="JP",
        flow_kind=FlowKind.SPEND,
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
    trip = TripFactory.create(name="By hand", start=SEP, source="manual")
    saved = _save(row, trip=trip.id)
    assert (saved.trip_id, saved.trip_locked, saved.flow_kind_locked) == (trip.id, True, False)


def test_clearing_trip_locks_it(row: Transaction) -> None:
    trip = TripFactory.create(name="Auto", start=SEP, source="auto")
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
    trip = TripFactory.create(name="By hand", start=SEP, source="manual")
    saved = _save(
        row, trip=trip.id, flow_kind=FlowKind.INCOME, trip_locked=False, flow_kind_locked=False
    )
    assert (saved.trip_id, saved.flow_kind) == (trip.id, FlowKind.INCOME)
    assert (saved.trip_locked, saved.flow_kind_locked) == (False, False)


def test_trip_and_kind_edits_go_through_the_review_services(
    row: Transaction, monkeypatch: pytest.MonkeyPatch
) -> None:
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
    trip = TripFactory.create(name="By hand", start=SEP, source="manual")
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


# Posting through the change form, as a browser does, with the values it showed.


@pytest.fixture
def staff(client: Client) -> Client:
    user = UserFactory.create(is_staff=True, is_superuser=True)
    client.force_login(user)
    return client


def _url(row: Transaction) -> str:
    return f"/admin/ledger/transaction/{row.id}/change/"


def _open(client: Client, row: Transaction) -> dict[str, str]:
    """Open the change form and return what it would post untouched."""
    response = client.get(_url(row))
    assert response.status_code == 200
    return form_values(response.content.decode())


def test_stale_form_keeps_what_a_sync_wrote(staff: Client, row: Transaction) -> None:
    groceries = CategoryFactory.create(name="Synthetic Groceries")
    trip = TripFactory.create(name="By hand", start=SEP, source="manual")
    form = _open(staff, row)
    # A sync categorises the row while the form is open.
    review.set_category(row.id, groceries.id, require_pending=False)
    Transaction.objects.filter(id=row.id).update(merchant="Synthetic Shop Ltd")

    response = staff.post(_url(row), {**form, "trip": str(trip.id)})
    assert response.status_code == 302
    saved = Transaction.objects.get(id=row.id)
    assert (saved.trip_id, saved.trip_locked) == (trip.id, True)
    assert (saved.category_id, saved.category_source) == (groceries.id, "manual")
    assert saved.merchant == "Synthetic Shop Ltd"


def test_untouched_stale_form_writes_nothing_back(staff: Client, row: Transaction) -> None:
    form = _open(staff, row)
    Transaction.objects.filter(id=row.id).update(
        flow_kind=FlowKind.INCOME, merchant="Synthetic Shop Ltd", needs_review=True
    )
    assert staff.post(_url(row), form).status_code == 302
    saved = Transaction.objects.get(id=row.id)
    assert (saved.flow_kind, saved.merchant, saved.needs_review) == (
        FlowKind.INCOME,
        "Synthetic Shop Ltd",
        True,
    )
    assert (saved.flow_kind_locked, saved.trip_locked) == (False, False)


def test_a_field_eddie_changed_on_a_stale_form_is_saved(staff: Client, row: Transaction) -> None:
    form = _open(staff, row)
    Transaction.objects.filter(id=row.id).update(merchant="Synthetic Shop Ltd")
    response = staff.post(_url(row), {**form, "description": "Kept by hand"})
    assert response.status_code == 302
    saved = Transaction.objects.get(id=row.id)
    assert (saved.description, saved.merchant) == ("Kept by hand", "Synthetic Shop Ltd")


def test_a_trip_deleted_before_the_save_saves_nothing(
    staff: Client, row: Transaction, monkeypatch: pytest.MonkeyPatch
) -> None:
    trip = TripFactory.create(name="Auto", start=SEP, source="auto")
    form = _open(staff, row)
    real = TransactionAdmin.save_form

    def delete_then_save(self: TransactionAdmin, *args: Any, **kwargs: Any) -> Any:
        # The trips stage deletes the trip after the form validated, before the save.
        Trip.objects.filter(id=trip.id).delete()
        return real(self, *args, **kwargs)

    monkeypatch.setattr(TransactionAdmin, "save_form", delete_then_save)
    response = staff.post(
        _url(row), {**form, "trip": str(trip.id), "merchant": "Renamed Shop"}, follow=True
    )
    assert response.status_code == 200
    saved = Transaction.objects.get(id=row.id)
    assert (saved.trip_id, saved.trip_locked, saved.merchant) == (None, False, "Synthetic Shop")
    messages = page_messages(response.content.decode())
    assert any("no longer exists" in m and "Nothing was saved" in m for m in messages), messages


def test_a_row_deleted_before_the_save_is_refused(
    staff: Client, row: Transaction, monkeypatch: pytest.MonkeyPatch
) -> None:
    form = _open(staff, row)
    real = TransactionAdmin.save_form

    def delete_then_save(self: TransactionAdmin, *args: Any, **kwargs: Any) -> Any:
        Transaction.objects.filter(id=row.id).delete()
        return real(self, *args, **kwargs)

    monkeypatch.setattr(TransactionAdmin, "save_form", delete_then_save)
    response = staff.post(_url(row), {**form, "merchant": "Renamed Shop"}, follow=True)
    assert response.status_code == 200
    assert not Transaction.objects.filter(merchant="Renamed Shop").exists()
    messages = page_messages(response.content.decode())
    assert any("no longer exists" in m for m in messages), messages


def test_kind_changed_with_the_lock_ticked_clears_the_review_item(
    staff: Client, row: Transaction
) -> None:
    Transaction.objects.filter(id=row.id).update(
        review_reason="transfer_unmatched", needs_review=True
    )
    row.refresh_from_db()
    form = _open(staff, row)
    response = staff.post(
        _url(row), {**form, "flow_kind": FlowKind.INCOME, "flow_kind_locked": "on"}
    )
    assert response.status_code == 302
    saved = Transaction.objects.get(id=row.id)
    assert (saved.flow_kind, saved.flow_kind_locked) == (FlowKind.INCOME, True)
    assert (saved.review_reason, saved.needs_review) == ("", False)


def test_clearing_the_kind_by_hand_is_refused(staff: Client, row: Transaction) -> None:
    form = _open(staff, row)
    response = staff.post(_url(row), {**form, "flow_kind": "", "flow_kind_locked": "on"})
    assert response.status_code == 200
    assert b"Choose a flow kind" in response.content
    saved = Transaction.objects.get(id=row.id)
    assert (saved.flow_kind, saved.flow_kind_locked) == (FlowKind.SPEND, False)


def test_clearing_the_kind_with_the_lock_unticked_hands_the_row_back(
    staff: Client, row: Transaction
) -> None:
    Transaction.objects.filter(id=row.id).update(flow_kind_locked=True)
    row.refresh_from_db()
    form = _open(staff, row)
    assert form["flow_kind_locked"] == "on"
    unticked = {k: v for k, v in form.items() if k != "flow_kind_locked"}
    response = staff.post(_url(row), {**unticked, "flow_kind": ""})
    assert response.status_code == 302, response.content
    saved = Transaction.objects.get(id=row.id)
    assert (saved.flow_kind, saved.flow_kind_locked) == ("", False)


def test_clearing_the_kind_of_an_unlocked_row_leaves_it_unlocked(
    staff: Client, row: Transaction
) -> None:
    form = _open(staff, row)
    assert "flow_kind_locked" not in form
    response = staff.post(_url(row), {**form, "flow_kind": ""})
    assert response.status_code == 302, response.content
    saved = Transaction.objects.get(id=row.id)
    assert (saved.flow_kind, saved.flow_kind_locked) == ("", False)


def test_clearing_the_kind_of_a_locked_row_is_refused(staff: Client, row: Transaction) -> None:
    Transaction.objects.filter(id=row.id).update(flow_kind_locked=True)
    row.refresh_from_db()
    form = _open(staff, row)
    response = staff.post(_url(row), {**form, "flow_kind": ""})
    assert response.status_code == 200
    assert b"Choose a flow kind" in response.content
    saved = Transaction.objects.get(id=row.id)
    assert (saved.flow_kind, saved.flow_kind_locked) == (FlowKind.SPEND, True)


def test_an_edit_that_clashes_with_a_sync_is_reported(
    staff: Client, row: Transaction, monkeypatch: pytest.MonkeyPatch
) -> None:
    form = _open(staff, row)
    real = TransactionAdmin.save_form

    def sync_then_save(self: TransactionAdmin, *args: Any, **kwargs: Any) -> Any:
        # A sync turns the spend into a refund after the form validated, so the original
        # amount Eddie typed now has the wrong sign and the database refuses the row.
        Transaction.objects.filter(id=row.id).update(amount=1000)
        return real(self, *args, **kwargs)

    monkeypatch.setattr(TransactionAdmin, "save_form", sync_then_save)
    response = staff.post(
        _url(row),
        {
            **form,
            "original_amount": "-1200",
            "original_currency": "EUR",
            "description": "Typed by hand",
        },
        follow=True,
    )
    assert response.status_code == 200
    messages = page_messages(response.content.decode())
    assert any("changed in a sync" in m and "Nothing was saved" in m for m in messages), messages
    # The view's transaction rolled back, the sync's write with it, as in the trip tests.
    saved = Transaction.objects.get(id=row.id)
    assert (saved.original_amount, saved.original_currency, saved.description) == (None, "", "")
    assert response.redirect_chain[-1][0] == _url(row)


def test_clearing_the_kind_of_a_row_locked_since_the_form_opened_is_refused(
    staff: Client, row: Transaction
) -> None:
    # Item 430: the form showed the row unlocked, then the API locked it with Eddie's kind.
    form = _open(staff, row)
    assert "flow_kind_locked" not in form
    review.set_kind(row.id, FlowKind.INCOME, require_pending=False)

    response = staff.post(_url(row), {**form, "flow_kind": ""}, follow=True)

    assert response.status_code == 200
    messages = page_messages(response.content.decode())
    assert any("locked" in m and "Nothing was saved" in m for m in messages), messages
    assert response.redirect_chain[-1][0] == _url(row)
    saved = Transaction.objects.get(id=row.id)
    assert (saved.flow_kind, saved.flow_kind_locked) == (FlowKind.INCOME, True)


def test_a_stale_form_that_unticks_the_lock_by_hand_still_hands_the_row_back(
    staff: Client, row: Transaction
) -> None:
    # Unticking is Eddie's own word on the lock, so it stands whatever the row has now.
    Transaction.objects.filter(id=row.id).update(flow_kind_locked=True)
    row.refresh_from_db()
    form = _open(staff, row)
    review.set_kind(row.id, FlowKind.INCOME, require_pending=False)
    unticked = {k: v for k, v in form.items() if k != "flow_kind_locked"}

    response = staff.post(_url(row), {**unticked, "flow_kind": ""})

    assert response.status_code == 302, response.content
    saved = Transaction.objects.get(id=row.id)
    assert (saved.flow_kind, saved.flow_kind_locked) == ("", False)
