"""Pair transfer legs and flag the ones a human must settle (spec S4.6).

The stage owns the `transfer_ambiguous` review reason and nothing else: it sets it on
ambiguous legs and clears it once a leg is paired or no longer ambiguous. A leg is no
refund and no purchase, so the auto refund links on the legs it pairs go, as in
`pair_with`. A leg Eddie linked by hand is his call, so it is never paired or flagged.
Logs carry no transaction contents.
"""

from collections.abc import Collection, Iterable
from datetime import date, timedelta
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


def _hold(made: list[Match], *, also: list[int]) -> tuple[list[Match], dict[int, Transaction]]:
    """Lock every row the stage will write, and keep the pairs that are still good.

    That is the legs about to be paired, with their links' rows, and `also`, the rows it
    will flag or unflag, all in one statement (`ledger.locking`). The rows were read without
    locks. Under them, a pair is dropped if a leg has since been linked by hand, paired,
    locked or unbooked, or had a refund link made to a row the lock didn't take. Such a
    leg is left as it is now for the next run to judge. Returns the pairs and the rows held.
    """
    ids = {i for m in made for i in (m.out_id, m.in_id)}
    if not ids and not also:
        return made, {}
    held = legs.hold_legs(ids, also=also)
    bad = _touched(legs.hand_links(ids)) | legs.links_moved(ids, held)
    bad |= {
        i
        for i in ids
        if i not in held or held[i].flow_kind_locked or held[i].status != Transaction.Status.BOOKED
    }
    paired = TransferPair.objects.filter(Q(out_txn_id__in=ids) | Q(in_txn_id__in=ids))
    bad |= {i for pair in paired.values_list("out_txn_id", "in_txn_id") for i in pair}
    return [m for m in made if m.out_id not in bad and m.in_id not in bad], held


def _clear(made: list[Match], held: Collection[int]) -> None:
    """Drop the auto links on the new pairs' legs, and give the rows they joined new kinds."""
    ids = {i for m in made for i in (m.out_id, m.in_id)}
    links = RefundLink.objects.filter(Q(refund_txn_id__in=ids) | Q(original_txn_id__in=ids))
    linked = _touched(links) & ids
    if not linked:
        return
    unlinked, freed = legs.clear_legs(linked, held)
    reclassify([*linked, *unlinked, *freed])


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
        remove: list[int] = []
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
            else:
                remove.append(pair.id)
                taken -= {out.id, into.id}
        if remove:
            TransferPair.objects.filter(id__in=remove).delete()
            counts["pairs_removed"] = len(remove)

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
        made, held = _hold(
            [m for m in found.pairs if m.out_id in acts or m.in_id in acts],
            also=[*flag, *unflag],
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
        _clear(made, held)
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
