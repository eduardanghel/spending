"""A transfer pair saved in the admin keeps refund links off its legs (#297).

It does what `pair_with` does: an auto link on either leg goes, freeing the purchase's
refund room, and a link Eddie made by hand makes the save refuse, naming the link.
"""

from datetime import date
from decimal import Decimal
from typing import Any

import pytest
from django.contrib.auth import get_user_model
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from connections.models import Account
from ledger.models import Category, RefundLink, Transaction, TransferPair
from ledger.pipeline import StageContext
from ledger.services.refunds import link_window
from tests.factories import AccountFactory, RefundLinkFactory, TransactionFactory

pytestmark = pytest.mark.django_db


def _row(account: Account, amount: int, day: str, **kw: Any) -> Transaction:
    fields: dict[str, Any] = {
        "booked_on": day,
        "merchant": "Corner Grocer",
        "flow_kind": "spend" if amount < 0 else "income",
        "converted": True,
    }
    fields.update(kw)
    return TransactionFactory.create(account=account, amount=amount, **fields)


def _fresh(row: Transaction) -> Transaction:
    return Transaction.objects.get(id=row.id)


def _client() -> Client:
    client = Client()
    user = get_user_model().objects.create_superuser("staff", "staff@example.com", "pw")
    client.force_login(user)
    return client


def _save_pair(out: Transaction, into: Transaction) -> Any:
    return _client().post(
        reverse("admin:ledger_transferpair_add"),
        {"out_txn": out.id, "in_txn": into.id, "confidence": "1", "method": "manual"},
    )


def _refunded_purchase(method: str) -> tuple[Transaction, Transaction]:
    """A purchase on 10 November and a credit on the 12th linked as its refund."""
    account = AccountFactory.create()
    groceries = Category.objects.get_or_create(name="Groceries")[0]
    purchase = _row(account, -2500, "2026-11-10", category=groceries, category_source="rule")
    credit = _row(
        account,
        2500,
        "2026-11-12",
        flow_kind="refund",
        category=groceries,
        category_source="refund",
    )
    RefundLinkFactory.create(refund_txn=credit, original_txn=purchase, method=method)
    return purchase, credit


def _other_leg(amount: int) -> Transaction:
    return _row(AccountFactory.create(), amount, "2026-11-12", merchant="Transfer")


def test_saving_a_pair_over_a_credit_with_an_auto_link_drops_the_link() -> None:
    purchase, credit = _refunded_purchase("auto")
    out = _other_leg(-2500)

    response = _save_pair(out, credit)

    assert response.status_code == 302, response.content
    assert TransferPair.objects.filter(out_txn=out, in_txn=credit).exists()
    assert not RefundLink.objects.exists()
    got = _fresh(credit)
    assert got.flow_kind == "transfer"
    assert (got.category_id, got.category_source) == (None, "")
    # The purchase's room is free again for a later refund, in a run that misses the credit.
    later = _row(purchase.account, 2500, "2026-11-25")
    link_window(StageContext(since=date(2026, 11, 21), until=date(2026, 11, 30)))
    assert RefundLink.objects.get(refund_txn=later).original_txn_id == purchase.id


def test_saving_a_pair_over_a_refunded_purchase_drops_its_refunds_links() -> None:
    purchase, credit = _refunded_purchase("auto")
    into = _other_leg(2500)

    response = _save_pair(purchase, into)

    assert response.status_code == 302, response.content
    assert not RefundLink.objects.exists()
    # The credit is no refund now, so it loses the copied category and its refund kind.
    got = _fresh(credit)
    assert (got.category_id, got.category_source) == (None, "")
    assert got.flow_kind != "refund"
    assert _fresh(purchase).flow_kind == "transfer"


@pytest.mark.parametrize("side", ["refund", "purchase"])
def test_saving_a_pair_over_a_hand_link_is_refused(side: str) -> None:
    purchase, credit = _refunded_purchase("manual")
    link = RefundLink.objects.get()
    if side == "refund":
        out, into = _other_leg(-2500), credit
    else:
        out, into = purchase, _other_leg(2500)

    response = _save_pair(out, into)

    assert response.status_code == 200
    errors = str(response.context["adminform"].form.non_field_errors())
    assert f"refund link {link.id}" in errors
    assert not TransferPair.objects.exists()
    assert RefundLink.objects.filter(id=link.id, method="manual").exists()
    assert _fresh(credit).flow_kind == "refund"


def test_saving_a_pair_unlocks_a_leg_locked_as_not_a_transfer() -> None:
    # Pairing is Eddie's newest word, as in `pair_with`, so the old "not a transfer" lock
    # goes. Kept, it would leave the leg counted as spend.
    out = _row(AccountFactory.create(), -2500, "2026-11-12", flow_kind_locked=True)
    into = _other_leg(2500)

    response = _save_pair(out, into)

    assert response.status_code == 302, response.content
    got = _fresh(out)
    assert (got.flow_kind, got.flow_kind_locked) == ("transfer", False)


def test_editing_a_pair_gives_the_leg_it_lets_go_its_kind_back() -> None:
    out, into, spare = _other_leg(-2500), _other_leg(2500), _other_leg(2500)
    pair = TransferPair.objects.create(out_txn=out, in_txn=into, method="manual", confidence=1)
    Transaction.objects.filter(id__in=[out.id, into.id]).update(flow_kind="transfer")

    response = _client().post(
        reverse("admin:ledger_transferpair_change", args=[pair.id]),
        {"out_txn": out.id, "in_txn": spare.id, "confidence": "1", "method": "manual"},
    )

    assert response.status_code == 302, response.content
    assert _fresh(spare).flow_kind == "transfer"
    assert _fresh(into).flow_kind != "transfer"


def _paired(**leg: Any) -> tuple[TransferPair, Transaction, Transaction]:
    """A manual pair whose legs already have the transfer kind, as `pair_with` leaves them."""
    out, into = _other_leg(-2500), _other_leg(2500)
    pair = TransferPair.objects.create(out_txn=out, in_txn=into, method="manual", confidence=1)
    Transaction.objects.filter(id__in=[out.id, into.id]).update(flow_kind="transfer", **leg)
    return pair, out, into


def test_deleting_a_pair_gives_its_legs_their_kinds_at_once() -> None:
    # Left as transfers until a sync's window happened to cover them, the legs would stay
    # out of the spend totals meanwhile.
    pair, out, into = _paired()

    response = _client().post(
        reverse("admin:ledger_transferpair_delete", args=[pair.id]), {"post": "yes"}
    )

    assert response.status_code == 302, response.content
    assert not TransferPair.objects.exists()
    assert (_fresh(out).flow_kind, _fresh(into).flow_kind) == ("spend", "income")


def test_deleting_pairs_from_the_list_gives_every_leg_its_kind() -> None:
    first, second = _paired(), _paired()

    response = _client().post(
        reverse("admin:ledger_transferpair_changelist"),
        {
            "action": "delete_selected",
            "_selected_action": [first[0].id, second[0].id],
            "post": "yes",
        },
    )

    assert response.status_code == 302, response.content
    assert not TransferPair.objects.exists()
    for _, out, into in (first, second):
        assert (_fresh(out).flow_kind, _fresh(into).flow_kind) == ("spend", "income")


def test_deleting_a_pair_locks_its_legs_debits_first() -> None:
    pair, out, into = _paired()

    with CaptureQueriesContext(connection) as ctx:
        _client().post(reverse("admin:ledger_transferpair_delete", args=[pair.id]), {"post": "yes"})

    locks = [q["sql"] for q in ctx.captured_queries if "FOR UPDATE" in q["sql"]]
    debits_first = 'ORDER BY "ledger_transaction"."amount" >= 0 ASC, "ledger_transaction"."id" ASC'
    assert locks and debits_first in locks[0], locks
    with connection.cursor() as cursor:
        cursor.execute(locks[0].replace(" FOR UPDATE", "").replace("%", "%%"))
        assert {r[0] for r in cursor.fetchall()} == {out.id, into.id}


def test_saving_a_pair_with_a_pending_leg_is_refused() -> None:
    out, into = _other_leg(-2500), _other_leg(2500)
    Transaction.objects.filter(id=into.id).update(status="pending")

    response = _save_pair(out, into)

    assert response.status_code == 200
    errors = response.context["adminform"].form.errors
    assert "Only booked transactions can be paired." in str(errors["in_txn"])
    assert not TransferPair.objects.exists()
    assert _fresh(into).flow_kind != "transfer"


def test_changing_only_the_confidence_leaves_the_legs_review_state_alone() -> None:
    # A lock or review item Eddie set on a leg after pairing it stays: only a new pair, or
    # a new leg, is a fresh decision about the legs.
    pair, out, into = _paired(
        flow_kind_locked=True, needs_review=True, review_reason="transfer_unmatched"
    )

    response = _client().post(
        reverse("admin:ledger_transferpair_change", args=[pair.id]),
        {"out_txn": out.id, "in_txn": into.id, "confidence": "0.5", "method": "manual"},
    )

    assert response.status_code == 302, response.content
    assert TransferPair.objects.get().confidence == Decimal("0.5")
    for row in (out, into):
        got = _fresh(row)
        assert (got.flow_kind_locked, got.needs_review, got.review_reason) == (
            True,
            True,
            "transfer_unmatched",
        )
