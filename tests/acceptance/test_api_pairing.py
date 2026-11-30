"""Pairing two rows as a transfer through the API takes effect at once, on the deployed stack.

The rows are synthetic and booked in a month long before any real data, so the spend they
add or take away can't move a figure another test checks. The test holds the sync lock, so
no sync's flow-kind stage can be what gives the legs their kinds. Messages carry ids and
status codes only.
"""

import datetime as dt
from typing import Any

import pytest

from tests.acceptance.conftest import Fetch
from tests.acceptance.insights_data import add_transaction, new_tag, run_stages, synthetic_account

# Its own month: test_api_spending uses 2001-03.
MONTH = dt.date(2001, 5, 1)

pytestmark = pytest.mark.usefixtures("sync_lock")


def auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _spending(fetch: Fetch, token: str) -> dict[str, Any]:
    resp = fetch(f"/api/v1/spending?month={MONTH:%Y-%m}&by=merchant", headers=auth(token))
    assert resp.status == 200, f"/spending got {resp.status}"
    body: dict[str, Any] = resp.body
    return body


def _kinds(fetch: Fetch, token: str, account_id: int) -> dict[int, str]:
    resp = fetch(f"/api/v1/transactions?account={account_id}&limit=100", headers=auth(token))
    assert resp.status == 200, f"/transactions got {resp.status}"
    return {r["id"]: r["flow_kind"] for r in resp.body["results"]}


def test_pairing_gives_both_legs_transfer_kinds_at_once_on_staging(
    fetch: Fetch, api_token: str
) -> None:
    from ledger.models import TransferPair

    tag = new_tag()
    merchant = f"Acceptance Paired {tag}"
    with (
        synthetic_account("Pair Out") as out_account,
        synthetic_account("Pair In") as in_account,
    ):
        # As an unmatched transfer looks before Eddie pairs it: spend on one side, income
        # on the other, the outgoing leg waiting in the inbox.
        out = add_transaction(
            out_account,
            amount=-4321,
            day=MONTH + dt.timedelta(days=9),
            merchant=merchant,
            review_reason="transfer_unmatched",
            needs_review=True,
        )
        into = add_transaction(
            in_account, amount=4321, day=MONTH + dt.timedelta(days=9), merchant=merchant
        )
        key = merchant.casefold()
        before = _spending(fetch, api_token)
        groups = {g["key"]: g["spend"]["amount"] for g in before["groups"]}
        assert groups.get(key) == 4321, "the unpaired outgoing leg should count as spend"

        resp = fetch(
            f"/api/v1/transactions/{out.id}",
            headers=auth(api_token),
            json_body={"kind": "transfer", "pair_with": into.id},
            method="PATCH",
        )

        assert resp.status == 200, f"PATCH got {resp.status}"
        assert resp.body["id"] == out.id
        assert resp.body["flow_kind"] == "transfer", resp.body["flow_kind"]
        assert TransferPair.objects.filter(out_txn_id=out.id, in_txn_id=into.id).exists()
        assert _kinds(fetch, api_token, out_account.id) == {out.id: "transfer"}
        assert _kinds(fetch, api_token, in_account.id) == {into.id: "transfer"}

        after = _spending(fetch, api_token)
        keys = {g["key"] for g in after["groups"]}
        assert key not in keys, "a paired transfer leg still counts as spend"
        assert after["total"]["amount"] == before["total"]["amount"] - 4321


# A month of its own, so the refund netted out and back in moves no other test's figures.
REFUND_MONTH = dt.date(2001, 6, 1)


def _month_spend(fetch: Fetch, token: str) -> int:
    resp = fetch(f"/api/v1/summary?month={REFUND_MONTH:%Y-%m}", headers=auth(token))
    assert resp.status == 200, f"/summary got {resp.status}"
    spend: int = resp.body["spend"]["amount"]
    return spend


def test_pairing_a_refunded_purchase_drops_the_refund_on_staging(
    fetch: Fetch, api_token: str
) -> None:
    """The refund of a purchase paired as a transfer stops lowering the month's spend."""
    from ledger.models import RefundLink, Transaction
    from ledger.stages import RefundsStage

    merchant = f"Acceptance Refunded Pair {new_tag()}"
    with (
        synthetic_account("Refunded Out") as out_account,
        synthetic_account("Refunded In") as in_account,
    ):
        purchase = add_transaction(
            out_account, amount=-4321, day=REFUND_MONTH + dt.timedelta(days=3), merchant=merchant
        )
        refund = add_transaction(
            out_account, amount=1500, day=REFUND_MONTH + dt.timedelta(days=9), merchant=merchant
        )
        into = add_transaction(
            in_account, amount=4321, day=REFUND_MONTH + dt.timedelta(days=3), merchant=merchant
        )
        # The real refunds stage makes the auto link, as a sync would.
        counts = run_stages(out_account.connection_id, RefundsStage())
        assert counts["refunds"]["linked"] == 1, "the credit was not linked to its purchase"
        link = RefundLink.objects.get(refund_txn=refund)
        assert (link.original_txn_id, link.method) == (purchase.id, "auto")
        assert Transaction.objects.get(id=refund.id).flow_kind == "refund"
        before = _month_spend(fetch, api_token)

        resp = fetch(
            f"/api/v1/transactions/{purchase.id}",
            headers=auth(api_token),
            json_body={"kind": "transfer", "pair_with": into.id},
            method="PATCH",
        )

        assert resp.status == 200, f"PATCH got {resp.status}"
        assert not RefundLink.objects.filter(refund_txn=refund).exists(), (
            "the refund of a purchase paired as a transfer is still linked"
        )
        got = Transaction.objects.get(id=refund.id)
        assert got.flow_kind != "refund", "the unlinked credit still has kind refund"
        assert _kinds(fetch, api_token, out_account.id) == {
            purchase.id: "transfer",
            refund.id: got.flow_kind,
        }
        # Before: the purchase less its refund. After: neither is spend.
        assert _month_spend(fetch, api_token) == before - (4321 - 1500), (
            "the month's spend still nets the refund of a transfer"
        )
