"""Keep transfer legs clear of refund links, wherever a pair is made.

A transfer leg is no purchase, so no refund can reverse it, and it is no refund either. So
whatever makes a pair (a pairing in the review API, a pair saved in the admin, the
transfers stage) locks the legs with the rows their auto links join, refuses or skips a
leg Eddie linked by hand, and then drops the auto links. Logs carry ids only.
"""

from collections.abc import Collection

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q, QuerySet

from ledger.locking import DEBITS_FIRST
from ledger.models import RefundLink, Transaction, TransferPair
from ledger.services.flow import reclassify
from ledger.services.refunds import auto_refunds_of, refunded_by, unlink_from, unlink_refunds


def hold_legs(leg_ids: Collection[int], *, also: Collection[int] = ()) -> dict[int, Transaction]:
    """Lock the legs, the refunds auto-linked to them and the purchases they refund.

    The refunds are credits and the purchases debits, so all of them are locked with the
    legs in one statement, debits first (`ledger.locking`). Locked after the legs, they
    would be out of order. `also` adds any other rows the caller will write. Call it inside
    the transaction that makes the pair. Returns every row held, by id; a row that is gone
    is missing from it.
    """
    ids = list(leg_ids)
    refunds = auto_refunds_of(ids)
    refunded = refunded_by(ids)
    return {
        r.id: r
        for r in Transaction.objects.select_for_update()
        .filter(id__in=[*ids, *also, *refunds, *refunded])
        .order_by(*DEBITS_FIRST)
    }


def links_moved(leg_ids: Collection[int], held: Collection[int]) -> set[int]:
    """The legs whose refund links changed since `hold_legs` read them.

    Read again under the legs' locks: the refunds stage may have linked a leg as a refund
    since the first read, or linked a refund to a leg. The row on the other end isn't held,
    and locking it now would break the order. Leaving the link in place could outlast every
    later run, so the caller refuses the pairing or skips the leg instead.
    """
    ids, rows = list(leg_ids), list(held)
    as_refund = (
        RefundLink.objects.filter(refund_txn_id__in=ids)
        .exclude(original_txn_id__in=rows)
        .values_list("refund_txn_id", flat=True)
    )
    as_purchase = (
        RefundLink.objects.filter(original_txn_id__in=ids, method=TransferPair.Method.AUTO)
        .exclude(refund_txn_id__in=rows)
        .values_list("original_txn_id", flat=True)
    )
    return set(as_refund) | set(as_purchase)


def hand_links(leg_ids: Collection[int]) -> list[RefundLink]:
    """The refund links Eddie made by hand that touch these rows, either way round."""
    ids = list(leg_ids)
    return list(
        RefundLink.objects.filter(
            Q(original_txn_id__in=ids) | Q(refund_txn_id__in=ids),
            method=TransferPair.Method.MANUAL,
        ).order_by("id")
    )


def refuse_hand_links(leg_ids: Collection[int]) -> None:
    """Refuse a pairing if either leg has a refund link Eddie made by hand.

    A transfer reverses no purchase and is no refund, so the link would have to go, and it's
    his decision. The message names the link, so he can find it in the admin.
    """
    ids = set(leg_ids)
    for link in hand_links(ids)[:1]:
        if link.original_txn_id in ids:
            what = f"Transaction {link.original_txn_id} has a refund linked by hand"
        else:
            what = f"Transaction {link.refund_txn_id} is linked by hand as a refund"
        raise ValidationError(
            f"{what} (refund link {link.id}). Remove that link in the admin before pairing "
            "it as a transfer.",
            code="invalid",
        )


def clear_legs(leg_ids: Collection[int], held: Collection[int]) -> tuple[list[int], list[int]]:
    """Drop the auto links on the legs, with the categories they gave, once they are paired.

    The refunds of a leg lose their links and so take the kinds they have without them,
    and a leg's own link goes too, freeing its purchase's room for another refund. Call it
    with the rows `hold_legs` locked still held, after `links_moved` found nothing new, so
    only refunds already held are locked again (`unlink_from`). Returns the refunds
    unlinked and the purchases freed, so the caller can give them the kinds they have now.
    """
    ids = list(leg_ids)
    return unlink_from(ids, among=held), unlink_refunds(ids)


# How many times `release_pairs` reads the legs again after an edit moved them. Each try
# needs another edit of the same pair to commit in the gap, so the last one is a safety net.
RELEASE_TRIES = 3


def _legs_of(pairs: QuerySet[TransferPair]) -> set[int]:
    return {i for pair in pairs.values_list("out_txn_id", "in_txn_id") for i in pair}


def release_pairs(pairs: QuerySet[TransferPair]) -> None:
    """Delete these pairs and give their legs at once the kinds they have without them.

    Left as transfers until a sync's window covered them, the legs would stay out of the
    spend totals meanwhile. The legs are locked first, in the one order (`hold_legs`), so
    the flow-kind stage can't write an old kind over the new one, and then the pairs, so
    their legs can't move. If an edit moved a leg between the read and the locks, the
    locks are let go and the legs read again; otherwise the new leg would stay a transfer
    with no pair. Locked late instead, it would break the order.
    """
    with transaction.atomic():
        pair_ids = list(pairs.values_list("id", flat=True))
        for attempt in range(1, RELEASE_TRIES + 1):
            point = transaction.savepoint_create()
            ids = _legs_of(TransferPair.objects.filter(id__in=pair_ids))
            hold_legs(ids)
            locked = TransferPair.objects.select_for_update().filter(id__in=pair_ids)
            now = _legs_of(locked.order_by("id"))
            if now <= ids:
                break
            if attempt < RELEASE_TRIES:
                transaction.savepoint_rollback(point)  # which lets go of its row locks
                continue
            # Still moving: hold the new legs too, late. Postgres breaks a deadlock this
            # could cause by rolling one side back, so nothing is left half done.
            hold_legs(now)
            ids |= now
        TransferPair.objects.filter(id__in=pair_ids).delete()
        reclassify(ids)
