"""The transfers stage keeps refund links off the legs it pairs, on the deployed stack (#297),
and clears the ones older pairs still carry, as does `clear_pair_refund_links` (#301).

Both accounts sit on one synthetic connection and the stages run scoped to it, so the
transfers stage can't pair a synthetic row with a real one. The rows are booked in a month
long before any real data, and the test holds the sync lock, so no real sync touches them
meanwhile. Messages carry ids only.
"""

import datetime as dt
import io
from collections.abc import Iterator
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any

import pytest

from tests.acceptance.insights_data import (
    add_transaction,
    manual_refund_link,
    new_tag,
    run_stages,
    synthetic_account,
)

if TYPE_CHECKING:
    from connections.models import Account
    from ledger.pipeline import Stage

# Its own month: test_api_pairing uses 2001-05 to 2001-07.
MONTH = dt.date(2001, 8, 1)

pytestmark = pytest.mark.usefixtures("sync_lock")


@contextmanager
def _two_accounts(label: str) -> Iterator[tuple["Account", "Account"]]:
    """Two current accounts on one synthetic connection, deleted with their rows after."""
    from connections.models import Account

    with synthetic_account(label) as home:
        other = Account.objects.create(
            connection_id=home.connection_id,
            external_id=f"acceptance-{new_tag()}",
            name=f"{home.name} Other",
            type="current",
            currency=home.currency,
        )
        yield home, other  # synthetic_account deletes every account on its institution


def _pipeline() -> list["Stage"]:
    """The stages that decide pairs, kinds and refund links, in the sync's order."""
    from ledger.stages import FlowKindStage, RefundsStage, TransfersStage

    return [TransfersStage(), FlowKindStage(), RefundsStage()]


def _run_from(since: dt.date, connection_id: int) -> dict[str, Any]:
    """Run the pipeline's stages on one connection from `since`, as a sync's window does."""
    from ledger.pipeline import StageContext

    ctx = StageContext(since=since, connection_ids=(connection_id,))
    counts = {}
    for stage in _pipeline():
        result = stage.run(ctx)
        assert result.ok, f"the {result.name} stage failed"
        counts[result.name] = result.counts
    return counts


def _refund_and_transfer(home: "Account", other: "Account", merchant: str) -> tuple[Any, ...]:
    """A purchase, a partial refund of it, and a debit from the other account three days
    after the refund for the same amount, so the refund looks like the transfer's other leg.

    Returns (purchase, credit, debit).
    """
    purchase = add_transaction(
        home, amount=-6000, day=MONTH + dt.timedelta(days=2), merchant=merchant
    )
    credit = add_transaction(home, amount=4321, day=MONTH + dt.timedelta(days=5), merchant=merchant)
    debit = add_transaction(
        other, amount=-4321, day=MONTH + dt.timedelta(days=8), merchant=f"{merchant} Transfer"
    )
    return purchase, credit, debit


def test_auto_pairing_a_credit_drops_its_auto_refund_link_on_staging() -> None:
    from ledger.models import RefundLink, Transaction, TransferPair
    from ledger.pipeline import StageContext
    from ledger.stages import RefundsStage

    merchant = f"Acceptance Paired Refund {new_tag()}"
    with _two_accounts("Paired Refund") as (home, other):
        purchase, credit, debit = _refund_and_transfer(home, other, merchant)
        # The refunds stage alone links the credit first, as an earlier sync would have.
        counts = run_stages(home.connection_id, RefundsStage())
        assert counts["refunds"]["linked"] == 1, "the credit was not linked to its purchase"
        assert RefundLink.objects.filter(refund_txn=credit, method="auto").exists()

        # The sync's window starts after the credit, so the refunds stage never decides
        # its link again. Only the transfers stage, pairing it from the debit, can drop it.
        counts = _run_from(MONTH + dt.timedelta(days=7), home.connection_id)

        assert counts["transfers"]["pairs_created"] == 1, "the transfers stage made no pair"
        assert TransferPair.objects.filter(out_txn=debit, in_txn=credit).exists(), (
            "the credit was not paired with the debit"
        )
        assert not RefundLink.objects.filter(refund_txn=credit).exists(), (
            "the credit paired as a transfer is still linked as a refund"
        )
        assert Transaction.objects.get(id=credit.id).flow_kind == "transfer"

        # A later refund, in a run whose window misses the paired credit, finds the
        # purchase's room free. A stale link would have used most of it.
        later = add_transaction(
            home, amount=6000, day=MONTH + dt.timedelta(days=20), merchant=merchant
        )
        ctx = StageContext(
            since=MONTH + dt.timedelta(days=15), connection_ids=(home.connection_id,)
        )
        result = RefundsStage().run(ctx)
        assert result.ok, "the refunds stage failed"
        assert RefundLink.objects.filter(refund_txn=later, original_txn=purchase).exists(), (
            "the purchase could not take a new refund after its credit was paired"
        )


def test_auto_pairing_never_pairs_a_leg_linked_by_hand_on_staging() -> None:
    from ledger.models import RefundLink, Transaction, TransferPair

    merchant = f"Acceptance Hand Linked Leg {new_tag()}"
    with _two_accounts("Hand Linked Leg") as (home, other):
        purchase, credit, debit = _refund_and_transfer(home, other, merchant)
        manual_refund_link(credit.id, purchase.id)
        link = RefundLink.objects.get(refund_txn=credit)

        counts = run_stages(home.connection_id, *_pipeline())

        assert counts["transfers"]["pairs_created"] == 0, "the transfers stage made a pair"
        paired = TransferPair.objects.filter(in_txn=credit) | TransferPair.objects.filter(
            out_txn=debit
        )
        assert not paired.exists(), "a leg linked by hand was paired as a transfer"
        assert RefundLink.objects.filter(id=link.id, method="manual").exists(), (
            "the hand link did not survive the pipeline"
        )
        for row in (credit, debit):
            got = Transaction.objects.get(id=row.id)
            assert got.review_reason != "transfer_ambiguous", (
                f"row {row.id} was flagged as an ambiguous transfer"
            )
        assert Transaction.objects.get(id=credit.id).flow_kind == "refund"


def _stale_pair(home: "Account", other: "Account", merchant: str) -> tuple[Any, ...]:
    """An auto pair as the stage left it before #299: the credit leg still auto-linked as the
    refund of an older purchase, its copied category kept.

    Returns (purchase, credit, debit, link).
    """
    from ledger.models import RefundLink, TransferPair

    purchase = add_transaction(
        home, amount=-6000, day=MONTH + dt.timedelta(days=2), merchant=merchant
    )
    credit = add_transaction(
        home,
        amount=4321,
        day=MONTH + dt.timedelta(days=5),
        merchant=merchant,
        flow_kind="transfer",
        category=purchase.category,
        category_source="refund",
    )
    debit = add_transaction(
        other,
        amount=-4321,
        day=MONTH + dt.timedelta(days=8),
        merchant=f"{merchant} Transfer",
        flow_kind="transfer",
    )
    TransferPair.objects.create(out_txn=debit, in_txn=credit, method="auto", confidence=1)
    link = RefundLink.objects.create(refund_txn=credit, original_txn=purchase, method="auto")
    return purchase, credit, debit, link


def test_a_sync_clears_an_older_pairs_auto_refund_link_on_staging() -> None:
    from ledger.models import RefundLink, Transaction

    merchant = f"Acceptance Stale Pair {new_tag()}"
    with _two_accounts("Stale Pair") as (home, other):
        _purchase, credit, debit, link = _stale_pair(home, other, merchant)

        # The window starts after the credit, so the refunds stage never judges its link
        # again. Only the transfers stage, keeping the pair from the debit, can drop it.
        counts = _run_from(MONTH + dt.timedelta(days=7), home.connection_id)

        assert counts["transfers"]["pairs_kept"] == 1, "the transfers stage did not keep the pair"
        assert not RefundLink.objects.filter(id=link.id).exists(), (
            "the kept pair's leg is still linked as a refund"
        )
        for row in (credit, debit):
            got = Transaction.objects.get(id=row.id)
            assert got.flow_kind == "transfer", f"row {row.id} reads as {got.flow_kind}"
        assert Transaction.objects.get(id=credit.id).category_source == "", (
            "the credit kept the category its refund link copied"
        )


def _clear_command() -> list[str]:
    """Run `clear_pair_refund_links` as the prod one-off would, and give its output lines.

    The test holds the sync lock, and Postgres advisory locks nest within a session, so
    the command takes it too and no sync runs in between.
    """
    from django.core.management import call_command

    out = io.StringIO()
    call_command("clear_pair_refund_links", stdout=out)
    return out.getvalue().splitlines()


def test_the_clear_command_clears_a_pair_outside_any_sync_window_on_staging() -> None:
    from ledger.models import RefundLink, Transaction

    merchant = f"Acceptance Stale Command {new_tag()}"
    with _two_accounts("Stale Command") as (home, other):
        # Booked in 2001, so no sync window reaches the pair: only the command can clear it.
        _purchase, credit, debit, link = _stale_pair(home, other, merchant)
        hand_purchase, hand_credit, _hand_debit, _ = _stale_pair(home, other, merchant)
        RefundLink.objects.filter(refund_txn=hand_credit).update(method="manual")

        first = _clear_command()

        assert not RefundLink.objects.filter(id=link.id).exists(), (
            f"the command left the pair's auto link: {first}"
        )
        for row in (credit, debit):
            got = Transaction.objects.get(id=row.id)
            assert got.flow_kind == "transfer", f"row {row.id} reads as {got.flow_kind}"
        assert RefundLink.objects.filter(
            refund_txn=hand_credit, original_txn=hand_purchase, method="manual"
        ).exists(), "the command removed a hand link"
        assert merchant not in "\n".join(first), "the command printed a merchant"

        second = _clear_command()

        assert second[0].startswith("pairs=0 links_removed=0 "), second
        assert second[-1] == "nothing to clear", second
        assert RefundLink.objects.filter(refund_txn=hand_credit, method="manual").exists()
