"""The admin on staging: behind IAP, and its change forms safe against syncs that land
while a form is open (spec S4.7, S4.12)."""

import datetime as dt
from collections.abc import Iterator
from typing import TYPE_CHECKING, Any

import pytest
from django.db.backends.base.base import BaseDatabaseWrapper

from tests.acceptance.admin_forms import page_messages
from tests.acceptance.admin_pages import admin_client, open_form
from tests.acceptance.conftest import Fetch
from tests.acceptance.insights_data import (
    add_transaction,
    new_tag,
    synthetic_account,
    synthetic_category,
    synthetic_trip,
)

if TYPE_CHECKING:
    from django.test import Client

    from ledger.models import Transaction, TransferPair, Trip

# Its own month for the pair tests: test_transfers_refund_links uses 2001-08.
PAIR_MONTH = dt.date(2001, 9, 1)


def test_admin_url_set(admin_url: str) -> None:
    assert admin_url.startswith("https://") or admin_url.startswith("http://")


@pytest.mark.parametrize(
    "path",
    [
        "/admin/",
        "/admin/insights/review/",
        "/admin/api/docs/",
        "/admin/api/openapi.json",
        "/static/drf_spectacular_sidecar/swagger-ui-dist/swagger-ui-bundle.js",
    ],
)
def test_admin_requires_iap(fetch: Fetch, admin_url: str, path: str) -> None:
    resp = fetch(admin_url + path, follow_redirects=False)
    headers = {k.lower(): v for k, v in resp.headers.items()}
    if resp.status == 302:
        assert "accounts.google.com" in headers.get("location", "")
    else:
        # IAP answers misconfiguration itself (a 502 with this header when the
        # project has no OAuth client), so show its body to name the cause.
        source = "IAP" if headers.get("x-goog-iap-generated-response") else "the service"
        assert resp.status in (401, 403), (
            f"unexpected status {resp.status} from {source}: {str(resp.body)[:200]}"
        )
    assert "Django administration" not in str(resp.body)


@pytest.fixture
def staff(db_connection: BaseDatabaseWrapper) -> Iterator["Client"]:
    with admin_client() as client:
        yield client


@pytest.fixture
def row(db_connection: BaseDatabaseWrapper) -> Iterator["Transaction"]:
    """A booked spend row on its own synthetic account, deleted afterwards."""
    from django.utils import timezone

    with synthetic_account("Admin") as account:
        yield add_transaction(
            account,
            amount=-1234,
            day=timezone.localdate() - dt.timedelta(days=3),
            merchant=f"Acceptance Admin {new_tag()}",
        )


@pytest.fixture
def trip(db_connection: BaseDatabaseWrapper) -> Iterator["Trip"]:
    from django.utils import timezone

    today = timezone.localdate()
    with synthetic_trip(
        start=today - dt.timedelta(days=10), end=today - dt.timedelta(days=5), countries=["JP"]
    ) as made:
        yield made


def _txn_url(row: "Transaction") -> str:
    return f"/admin/ledger/transaction/{row.id}/change/"


def _trip_url(trip: "Trip") -> str:
    return f"/admin/ledger/trip/{trip.id}/change/"


def _messages(response: Any) -> list[str]:
    assert response.status_code == 200, f"the admin answered {response.status_code}"
    return page_messages(response.content.decode())


def test_stale_transaction_form_keeps_the_sync_category(
    staff: "Client", row: "Transaction", trip: "Trip"
) -> None:
    from ledger.domain.rules import fold
    from ledger.models import Rule, Transaction
    from ledger.services.review import set_category

    with synthetic_category("Acceptance Admin") as category:
        try:
            form = open_form(staff, _txn_url(row))
            # A sync categorises the row while Eddie has the form open.
            set_category(row.id, category.id, require_pending=False)
            response = staff.post(_txn_url(row), {**form, "trip": str(trip.id)})
            assert response.status_code == 302, f"the save answered {response.status_code}"
            saved = Transaction.objects.get(id=row.id)
            assert saved.category_id == category.id, "the stale form overwrote the category"
            assert (saved.trip_id, saved.trip_locked) == (trip.id, True)
        finally:
            Transaction.objects.filter(id=row.id).update(category=None)
            Rule.objects.filter(
                source=Rule.Source.LEARNED, match_merchant_exact=fold(row.merchant)
            ).delete()


def test_a_trip_that_no_longer_exists_saves_nothing(
    staff: "Client", row: "Transaction", trip: "Trip", monkeypatch: pytest.MonkeyPatch
) -> None:
    from ledger.admin import TransactionAdmin
    from ledger.models import Transaction, Trip

    form = open_form(staff, _txn_url(row))
    changed = {**form, "trip": str(trip.id), "description": "Changed in the admin"}

    # A sync removes the trip after the form checked it, before the save. The delete runs
    # in the view's transaction, so it rolls back with the refused save.
    real = TransactionAdmin.save_form

    def delete_then_save(self: TransactionAdmin, *args: Any, **kwargs: Any) -> Any:
        Trip.objects.filter(id=trip.id).delete()
        return real(self, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(TransactionAdmin, "save_form", delete_then_save)
        messages = _messages(staff.post(_txn_url(row), changed, follow=True))
    assert any("no longer exists" in m and "Nothing was saved" in m for m in messages), messages
    saved = Transaction.objects.get(id=row.id)
    assert (saved.trip_id, saved.trip_locked, saved.description) == (None, False, "")

    # A trip already gone when the form is posted is refused by the form itself.
    gone = Trip.objects.create(name=f"Acceptance Gone {new_tag()}", start=trip.start)
    gone_id = gone.id
    gone.delete()
    response = staff.post(_txn_url(row), {**changed, "trip": str(gone_id)})
    assert response.status_code == 200, f"a vanished trip id gave {response.status_code}"
    assert b"Select a valid choice" in response.content, "the form showed no error"
    saved = Transaction.objects.get(id=row.id)
    assert (saved.trip_id, saved.trip_locked, saved.description) == (None, False, "")


def test_kind_changed_with_the_lock_ticked_clears_the_review_item(
    staff: "Client", row: "Transaction"
) -> None:
    from ledger.models import FlowKind, Transaction

    Transaction.objects.filter(id=row.id).update(
        review_reason="transfer_unmatched", needs_review=True
    )
    form = open_form(staff, _txn_url(row))
    response = staff.post(
        _txn_url(row), {**form, "flow_kind": FlowKind.FEE, "flow_kind_locked": "on"}
    )
    assert response.status_code == 302, f"the save answered {response.status_code}"
    saved = Transaction.objects.get(id=row.id)
    assert (saved.flow_kind, saved.flow_kind_locked) == (FlowKind.FEE, True)
    assert (saved.review_reason, saved.needs_review) == ("", False), "the item stayed open"


def test_a_blank_kind_with_the_lock_unticked_hands_the_row_back(
    staff: "Client", row: "Transaction"
) -> None:
    from ledger.models import Transaction

    Transaction.objects.filter(id=row.id).update(flow_kind_locked=True)
    form = open_form(staff, _txn_url(row))
    assert form.get("flow_kind_locked") == "on", "the form didn't show the lock ticked"
    unticked = {k: v for k, v in form.items() if k != "flow_kind_locked"}
    response = staff.post(_txn_url(row), {**unticked, "flow_kind": ""})
    assert response.status_code == 302, f"the save answered {response.status_code}"
    saved = Transaction.objects.get(id=row.id)
    assert (saved.flow_kind, saved.flow_kind_locked) == ("", False)


def test_a_blank_kind_with_the_lock_ticked_is_refused(staff: "Client", row: "Transaction") -> None:
    from ledger.models import FlowKind, Transaction

    Transaction.objects.filter(id=row.id).update(flow_kind_locked=True)
    form = open_form(staff, _txn_url(row))
    response = staff.post(_txn_url(row), {**form, "flow_kind": "", "flow_kind_locked": "on"})
    assert response.status_code == 200, f"the save answered {response.status_code}"
    assert b"Choose a flow kind" in response.content, "the form showed no error"
    saved = Transaction.objects.get(id=row.id)
    assert (saved.flow_kind, saved.flow_kind_locked) == (FlowKind.SPEND, True)


def test_trip_deleted_by_a_sync_mid_save_is_reported(
    staff: "Client", trip: "Trip", monkeypatch: pytest.MonkeyPatch
) -> None:
    from ledger.admin import TripAdmin
    from ledger.models import Trip

    form = open_form(staff, _trip_url(trip))
    real = TripAdmin.save_form

    def delete_then_save(self: TripAdmin, *args: Any, **kwargs: Any) -> Any:
        Trip.objects.filter(id=trip.id).delete()  # rolls back with the refused save
        return real(self, *args, **kwargs)

    name = f"Acceptance Renamed {new_tag()}"
    with monkeypatch.context() as patch:
        patch.setattr(TripAdmin, "save_form", delete_then_save)
        messages = _messages(staff.post(_trip_url(trip), {**form, "name": name}, follow=True))
    assert any("no longer exists" in m for m in messages), messages
    assert not Trip.objects.filter(name=name).exists(), "the rename was saved"


def test_trip_change_that_no_longer_fits_is_reported(staff: "Client", trip: "Trip") -> None:
    from ledger.models import Trip

    form = open_form(staff, _trip_url(trip))
    # A sync moves the start later while the form is open.
    later = trip.start + dt.timedelta(days=2)
    Trip.objects.filter(id=trip.id).update(start=later)
    # An end on the old first day was fine in the form, but ends before the new start.
    end = trip.start.isoformat()
    messages = _messages(staff.post(_trip_url(trip), {**form, "end": end}, follow=True))
    assert any("no longer fits" in m and "Nothing was saved" in m for m in messages), messages
    trip.refresh_from_db()
    assert (trip.start, trip.end) == (later, later + dt.timedelta(days=3))


def test_a_learned_rule_with_no_merchant_is_refused(staff: "Client") -> None:
    """A merchant that folds to nothing would let a learned rule match every merchant."""
    from ledger.models import Rule

    with synthetic_category("Acceptance Empty Rule") as category:
        try:
            response = staff.post(
                "/admin/ledger/rule/add/",
                {
                    "match_merchant_regex": "",
                    "match_merchant_exact": "\u2003",
                    "match_amount_min": "-1",
                    "match_amount_max": "",
                    "set_category": str(category.id),
                    "set_flow_kind": "",
                    "priority": "0",
                    "source": "learned",
                    "is_active": "on",
                },
            )
            assert response.status_code == 200, f"the save answered {response.status_code}"
            assert b"A learned rule needs a merchant to match." in response.content
            assert not Rule.objects.filter(set_category=category).exists(), "the rule was saved"
        finally:
            # A rule saved by mistake matches every merchant, so it must not outlive the
            # test, whatever happens to the category it points at.
            Rule.objects.filter(set_category=category).delete()


@pytest.fixture
def legs(
    db_connection: BaseDatabaseWrapper, sync_lock: None
) -> Iterator[tuple["Transaction", "Transaction"]]:
    """A debit and a credit for the same amount on two accounts of one synthetic connection.

    They are booked in a month long before any real data, under the sync lock, so no real
    sync pairs or reclassifies them meanwhile. Deleted afterwards with their accounts.
    """
    from connections.models import Account

    merchant = f"Acceptance Admin Pair {new_tag()}"
    with synthetic_account("Admin Pair") as home:
        other = Account.objects.create(
            connection_id=home.connection_id,
            external_id=f"acceptance-{new_tag()}",
            name=f"{home.name} Other",
            type="current",
            currency=home.currency,
        )
        day = PAIR_MONTH + dt.timedelta(days=3)
        yield (
            add_transaction(home, amount=-4321, day=day, merchant=merchant),
            add_transaction(other, amount=4321, day=day, merchant=f"{merchant} In"),
        )


def _paired(out: "Transaction", into: "Transaction") -> "TransferPair":
    """Pair the legs as Eddie does from the review inbox, so both become transfers."""
    from ledger.models import Transaction, TransferPair
    from ledger.services.review import pair_with

    pair_with(out.id, into.id, require_pending=False)
    kinds = set(Transaction.objects.filter(id__in=[out.id, into.id]).values_list("flow_kind"))
    assert kinds == {("transfer",)}, f"pairing gave the legs {kinds}"
    return TransferPair.objects.get(out_txn=out, in_txn=into)


def test_deleting_a_pair_gives_its_legs_their_kinds_at_once(
    staff: "Client", legs: tuple["Transaction", "Transaction"]
) -> None:
    from ledger.models import Transaction, TransferPair

    out, into = legs
    pair = _paired(out, into)

    response = staff.post(f"/admin/ledger/transferpair/{pair.id}/delete/", {"post": "yes"})

    assert response.status_code == 302, f"the delete answered {response.status_code}"
    assert not TransferPair.objects.filter(id=pair.id).exists(), "the pair is still there"
    kinds = (
        Transaction.objects.get(id=out.id).flow_kind,
        Transaction.objects.get(id=into.id).flow_kind,
    )
    assert kinds == ("spend", "income"), f"the legs were left as {kinds} until a sync"


def test_the_pair_form_refuses_a_pending_leg(
    staff: "Client", legs: tuple["Transaction", "Transaction"]
) -> None:
    from ledger.models import Transaction, TransferPair

    out, into = legs
    Transaction.objects.filter(id=into.id).update(status=Transaction.Status.PENDING)

    response = staff.post(
        "/admin/ledger/transferpair/add/",
        {"out_txn": str(out.id), "in_txn": str(into.id), "confidence": "1", "method": "manual"},
    )

    assert response.status_code == 200, f"the save answered {response.status_code}"
    assert b"Only booked transactions can be paired." in response.content, "no form error"
    assert not TransferPair.objects.filter(in_txn=into).exists(), "the pending leg was paired"
    assert Transaction.objects.get(id=into.id).flow_kind == "income"


def test_a_confidence_edit_leaves_the_legs_review_state_alone(
    staff: "Client", legs: tuple["Transaction", "Transaction"]
) -> None:
    from ledger.models import Transaction

    out, into = legs
    pair = _paired(out, into)
    # Eddie locks a leg and a review item lands on it after the pairing.
    Transaction.objects.filter(id=out.id).update(
        flow_kind_locked=True, needs_review=True, review_reason="transfer_unmatched"
    )
    url = f"/admin/ledger/transferpair/{pair.id}/change/"
    form = open_form(staff, url)

    response = staff.post(url, {**form, "confidence": "0.5"})

    assert response.status_code == 302, f"the save answered {response.status_code}"
    saved = Transaction.objects.get(id=out.id)
    got = (saved.flow_kind_locked, saved.needs_review, saved.review_reason)
    assert got == (True, True, "transfer_unmatched"), f"the edit changed the leg to {got}"
