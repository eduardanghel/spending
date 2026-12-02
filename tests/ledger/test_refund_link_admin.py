"""A refund link saved in the admin is Eddie's, so it is always `manual` (#348).

The refunds stage owns `auto` links: it makes, moves and drops them, and the refund fixes
assume nothing else does. So the admin form offers no `method`, and a posted one is ignored.
"""

import pytest
from django.test import Client
from django.urls import reverse

from connections.models import Account
from ledger.models import RefundLink, Transaction
from tests.acceptance.admin_forms import form_values
from tests.factories import AccountFactory, RefundLinkFactory, TransactionFactory
from tests.ledger.test_refund_link_race import _staff_client

pytestmark = pytest.mark.django_db


def _row(account: Account, amount: int, day: str) -> Transaction:
    return TransactionFactory.create(
        account=account,
        amount=amount,
        booked_on=day,
        merchant="Corner Grocer",
        flow_kind="spend" if amount < 0 else "refund",
        converted=True,
    )


@pytest.fixture
def staff() -> Client:
    return _staff_client()


def test_the_add_form_offers_no_method(staff: Client) -> None:
    response = staff.get(reverse("admin:ledger_refundlink_add"))
    assert response.status_code == 200
    fields = form_values(response.content.decode())
    assert "refund_txn" in fields
    assert "method" not in fields
    assert 'name="method"' not in response.content.decode()


def test_a_link_added_in_the_admin_is_manual_whatever_is_posted(staff: Client) -> None:
    account = AccountFactory.create()
    purchase = _row(account, -2500, "2026-11-10")
    refund = _row(account, 2500, "2026-11-12")

    response = staff.post(
        reverse("admin:ledger_refundlink_add"),
        {"refund_txn": refund.id, "original_txn": purchase.id, "method": "auto"},
    )

    assert response.status_code == 302, response.content.decode()[:2000]
    assert RefundLink.objects.get(refund_txn=refund).method == "manual"


def test_moving_an_auto_link_in_the_admin_makes_it_manual(staff: Client) -> None:
    """Left `auto`, the next refunds run would decide it again and could move it back."""
    account = AccountFactory.create()
    first = _row(account, -2500, "2026-11-10")
    second = _row(account, -2500, "2026-11-11")
    refund = _row(account, 2500, "2026-11-12")
    link = RefundLinkFactory.create(refund_txn=refund, original_txn=first, method="auto")

    response = staff.post(
        reverse("admin:ledger_refundlink_change", args=[link.id]),
        {"refund_txn": refund.id, "original_txn": second.id, "method": "auto"},
    )

    assert response.status_code == 302
    link.refresh_from_db()
    assert (link.original_txn_id, link.method) == (second.id, "manual")


def test_saving_an_auto_link_unchanged_leaves_it_to_the_stage(staff: Client) -> None:
    account = AccountFactory.create()
    purchase = _row(account, -2500, "2026-11-10")
    refund = _row(account, 2500, "2026-11-12")
    link = RefundLinkFactory.create(refund_txn=refund, original_txn=purchase, method="auto")
    url = reverse("admin:ledger_refundlink_change", args=[link.id])

    page = staff.get(url)
    assert "method" not in form_values(page.content.decode())
    response = staff.post(url, {"refund_txn": refund.id, "original_txn": purchase.id})

    assert response.status_code == 302
    link.refresh_from_db()
    assert link.method == "auto"
