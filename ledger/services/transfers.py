"""Pair transfer legs and flag the ones a human must settle (spec S4.6).

The stage owns the `transfer_ambiguous` review reason and nothing else: it sets it on
ambiguous legs and clears it once a leg is paired or no longer ambiguous. A leg is no
refund and no purchase, so the auto refund links on the legs it pairs go, as in
`pair_with`, and so do any left on the older pairs it keeps (pairs made before #299 kept
them). `clear_pair_links` does the same across all history. A leg Eddie linked by hand is
his call, so it is never paired or flagged. Logs carry no transaction contents.
"""

from collections.abc import Collection, Iterable
from dataclasses import dataclass
from datetime import date, timedelta
from functools import reduce
from operator import or_
from typing import Any

from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from ledger.domain.transfers import MAX_DAY_GAP, Leg, Match, is_edge, match_transfers
from ledger.models import RefundLink, Transaction, TransferPair
from ledger.pipeline import StageContext, StageResult
from ledger.services import legs
from ledger.services.flow import reclassify
from ledger.services.imports import SYNC_LOCK
from spending.locks import job_lock

NAME = "transfers"
_AMBIGUOUS = Transaction.ReviewReason.TRANSFER_AMBIGUOUS.value


def _eligible(row: Transaction) -> bool:
    return (
        row.status == Transaction.Status.BOOKED
        and row.amount != 0
        and row.amount_reporting is not None
        and row.reporting_currency == settings.REPORTING_CURRENCY
        and row.account.is_active
        and not row.flow_kind_locked
    )


def _leg(row: Transaction) -> Leg:
    assert row.amount_reporting is not None  # _eligible checked it
    return Leg(
        id=row.id,
        account_id=row.account_id,
        account_type=row.account.type,
        booked_on=row.booked_on,
        amount=row.amount,
        currency=row.currency,
        amount_reporting=row.amount_reporting,
    )


def _window(ctx: StageContext, pad: int) -> Q:
    q = Q()
    if ctx.since is not None:
        q &= Q(booked_on__gte=ctx.since - timedelta(days=pad))
    if ctx.until is not None:
        q &= Q(booked_on__lte=ctx.until + timedelta(days=pad))
    return q


def _inside(ctx: StageContext, day: date) -> bool:
    """Whether `day` is in the run's own window, where it may write and flag."""
    return (ctx.since is None or day >= ctx.since) and (ctx.until is None or day <= ctx.until)


def _touched(links: Iterable[RefundLink]) -> set[int]:
    """Every row these refund links join, on either side."""
    return {i for link in links for i in (link.refund_txn_id, link.original_txn_id)}


def _hold(
    made: list[Match],
    *,
    also: list[int],
    kept: Collection[int] = (),
    drop: Collection[tuple[int, int, int]] = (),
) -> tuple[list[Match], set[int], dict[int, Transaction], int]:
    """Lock every row the stage will write, and keep the pairs and legs that are still good.

    That is the legs about to be paired, `kept`, the legs of older pairs that carry refund
    links, the rows those links join, `also`, the rows it will flag or unflag, and the legs
    of `drop`, the stale pairs it deletes, all in one statement (`ledger.locking`). The
    stale pairs go only once their legs are held, because a pair is locked after its legs
    by every writer, and the other order deadlocks with a pair deleted in the admin. A
    stale pair whose legs moved since the read is left for the next run to judge.

    The rows were read without locks. Under them, a new pair is dropped if a leg has since
    been linked by hand, paired, locked or unbooked, or had a refund link made to a row the
    lock didn't take. Such a leg is left as it is now for the next run to judge, as is a
    kept leg that fails `_still_stale`. Returns the new pairs, the kept legs to clear, the
    rows held and how many stale pairs went.
    """
    ids = {i for m in made for i in (m.out_id, m.in_id)}
    gone = {i for _, out, into in drop for i in (out, into)}
    if not ids and not kept and not also and not gone:
        return made, set(), {}, 0
    held = legs.hold_legs(ids | set(kept), also=[*also, *gone])
    removed = 0
    if drop:
        as_read = [Q(pk=pair_id, out_txn_id=out, in_txn_id=into) for pair_id, out, into in drop]
        removed, _ = TransferPair.objects.filter(reduce(or_, as_read)).delete()
    bad = _touched(legs.hand_links(ids)) | legs.links_moved(ids, held)
    bad |= {i for i in ids if not _writable(held.get(i))}
    paired = TransferPair.objects.filter(Q(out_txn_id__in=ids) | Q(in_txn_id__in=ids))
    bad |= {i for pair in paired.values_list("out_txn_id", "in_txn_id") for i in pair}
    good = [m for m in made if m.out_id not in bad and m.in_id not in bad]
    return good, _still_stale(kept, held), held, removed


def _writable(row: Transaction | None) -> bool:
    """Whether a held leg is still one the stage may pair or clear: booked, kind not locked."""
    return row is not None and not row.flow_kind_locked and row.status == Transaction.Status.BOOKED


def _still_stale(leg_ids: Collection[int], held: dict[int, Transaction]) -> set[int]:
    """The legs of existing pairs whose auto links can go, judged under `hold_legs`' locks.

    A leg is left alone if it is no longer paired, is locked or unbooked, or has a hand
    link (Eddie's call), or a link to a row the lock didn't take (`links_moved`).
    """
    ids = set(leg_ids)
    if not ids:
        return set()
    paired = TransferPair.objects.filter(Q(out_txn_id__in=ids) | Q(in_txn_id__in=ids))
    still = {i for pair in paired.values_list("out_txn_id", "in_txn_id") for i in pair} & ids
    bad = _touched(legs.hand_links(ids)) | legs.links_moved(ids, held)
    return {i for i in still - bad if _writable(held.get(i))}


def _linked(ids: Collection[int]) -> set[int]:
    """The rows among `ids` that a refund link joins, on either side."""
    links = RefundLink.objects.filter(Q(refund_txn_id__in=ids) | Q(original_txn_id__in=ids))
    return _touched(links) & set(ids)


def _clear(leg_ids: Collection[int], held: Collection[int]) -> int:
    """Drop the auto links on paired legs, and give the rows they joined new kinds.

    Returns how many links went.
    """
    linked = _linked(leg_ids)
    if not linked:
        return 0
    links = RefundLink.objects.filter(Q(refund_txn_id__in=linked) | Q(original_txn_id__in=linked))
    before = links.count()
    unlinked, freed = legs.clear_legs(linked, held)
    reclassify([*linked, *unlinked, *freed])
    return before - links.count()


def _set_reason(ids: Iterable[int], **fields: Any) -> None:
    Transaction.objects.filter(id__in=list(ids)).update(updated_at=timezone.now(), **fields)


def match_window(ctx: StageContext) -> StageResult:
    """Pair and flag the legs booked in the run's window.

    The matcher sees legs up to twice the day gap beyond the window, so a leg at the edge
    is judged against everything that could compete for it; only legs booked inside the
    window are paired or flagged. With `connection_ids` set, transfers to accounts outside
    the scope are not seen (that scoping exists for the acceptance harness).
    """
    counts = {"pairs_created": 0, "pairs_kept": 0, "pairs_removed": 0, "ambiguous": 0}
    with transaction.atomic():
        scoped = Transaction.objects.filter(_window(ctx, 2 * MAX_DAY_GAP)).select_related("account")
        if ctx.connection_ids:
            scoped = scoped.filter(account__connection_id__in=ctx.connection_ids)
        rows = {row.id: row for row in scoped}
        pairs = list(
            TransferPair.objects.filter(Q(out_txn_id__in=rows) | Q(in_txn_id__in=rows))
            .select_related("out_txn__account", "in_txn__account")
            .order_by("id")
        )
        # A leg Eddie linked by hand as a refund, or as a refund's purchase, is his call.
        seen = rows.keys() | {i for p in pairs for i in (p.out_txn_id, p.in_txn_id)}
        hand = _touched(legs.hand_links(seen))

        def eligible(row: Transaction) -> bool:
            return _eligible(row) and row.id not in hand

        # Every pair that touches a row in the window. Its legs never go back to the matcher.
        taken: set[int] = set()
        remove: list[tuple[int, int, int]] = []
        kept: set[int] = set()
        gap = timedelta(days=MAX_DAY_GAP)
        near = {
            r.id
            for r in rows.values()
            if (ctx.since is None or r.booked_on >= ctx.since - gap)
            and (ctx.until is None or r.booked_on <= ctx.until + gap)
        }
        for pair in pairs:
            taken |= {pair.out_txn_id, pair.in_txn_id}
            if pair.out_txn_id not in near and pair.in_txn_id not in near:
                continue  # only seen through the padding: an earlier run's call
            if pair.method != TransferPair.Method.AUTO:
                continue  # Eddie's call: never read, never deleted
            out, into = pair.out_txn, pair.in_txn
            if ctx.connection_ids and not (
                out.account.connection_id in ctx.connection_ids
                and into.account.connection_id in ctx.connection_ids
            ):
                continue  # a leg outside the run's connections: not ours to touch
            if eligible(out) and eligible(into) and is_edge(_leg(out), _leg(into)):
                counts["pairs_kept"] += 1
                kept |= {out.id, into.id}
            else:
                remove.append((pair.id, out.id, into.id))
                taken -= {out.id, into.id}

        found = match_transfers(
            [_leg(r) for r in rows.values() if r.id not in taken and eligible(r)]
        )
        acts = {i for i, r in rows.items() if _inside(ctx, r.booked_on)}
        ambiguous = found.ambiguous & acts
        flag = [i for i in ambiguous if rows[i].review_reason != _AMBIGUOUS]
        unflag = [
            r.id
            for r in rows.values()
            if r.id in acts and r.review_reason == _AMBIGUOUS and r.id not in ambiguous
        ]
        # A pair kept from before #299 may still carry auto links: they go, as on new pairs.
        made, stale, held, counts["pairs_removed"] = _hold(
            [m for m in found.pairs if m.out_id in acts or m.in_id in acts],
            also=[*flag, *unflag],
            kept=_linked(kept),
            drop=remove,
        )
        TransferPair.objects.bulk_create(
            TransferPair(
                out_txn_id=m.out_id,
                in_txn_id=m.in_id,
                method=TransferPair.Method.AUTO,
                confidence=m.confidence,
            )
            for m in made
        )
        _clear({i for m in made for i in (m.out_id, m.in_id)} | stale, held)
        counts["pairs_created"] = len(made)

        # Decided again under the locks: a row Eddie settled or paired since the read is
        # his now.
        now_paired = TransferPair.objects.filter(Q(out_txn_id__in=flag) | Q(in_txn_id__in=flag))
        settled = {i for p in now_paired.values_list("out_txn_id", "in_txn_id") for i in p}
        flag = [
            i
            for i in flag
            if i in held
            and i not in settled
            and not held[i].flow_kind_locked
            and held[i].review_reason != _AMBIGUOUS
        ]
        unflag = [i for i in unflag if i in held and held[i].review_reason == _AMBIGUOUS]
        _set_reason(flag, needs_review=True, review_reason=_AMBIGUOUS)
        _set_reason(unflag, needs_review=False, review_reason="")
        # The window's ambiguous rows that carry the flag now, those flagged by an earlier
        # run included. A row Eddie settled since the first read isn't one of them.
        counts["ambiguous"] = Transaction.objects.filter(
            id__in=ambiguous, review_reason=_AMBIGUOUS
        ).count()
    return StageResult(NAME, ok=True, counts=counts)


@dataclass(frozen=True, slots=True)
class PairLinks:
    """What `clear_pair_links` did: counts only."""

    pairs: int  # pairs with a leg it cleared
    links_removed: int
    skipped: int  # pairs with a link it left, for a hand link or a locked or unbooked leg


def clear_pair_links() -> PairLinks | None:
    """Drop the auto refund links left on every transfer pair's legs, across all history.

    The stage clears the pairs it keeps in a sync's window, and this clears the rest, for
    pairs made before #299. Manual pairs count too: a pair is a transfer whoever made it.
    A pair with a hand link on either leg is left whole, and so is a locked or unbooked
    leg. Holds the sync lock, so no sync pairs or links rows meanwhile. None, with nothing
    changed, if a sync holds it.
    """
    with job_lock(SYNC_LOCK) as got:
        if not got:
            return None
        with transaction.atomic():
            pairs = list(TransferPair.objects.values_list("out_txn_id", "in_txn_id"))
            linked = _linked({i for pair in pairs for i in pair})
            # A pair with a leg Eddie linked by hand is his to settle, as in the stage.
            hand = _touched(legs.hand_links(linked))
            linked -= {i for pair in pairs if hand & set(pair) for i in pair}
            _, stale, held, _ = _hold([], also=[], kept=linked)
            removed = _clear(stale, held)
            left = _linked({i for pair in pairs for i in pair})
    return PairLinks(
        pairs=sum(1 for pair in pairs if stale & set(pair)),
        links_removed=removed,
        skipped=sum(1 for pair in pairs if left & set(pair)),
    )
