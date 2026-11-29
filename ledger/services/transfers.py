"""Pair transfer legs and flag the ones a human must settle (spec S4.6).

The stage owns the `transfer_ambiguous` review reason and nothing else: it sets it on
ambiguous legs and clears it once a leg is paired or no longer ambiguous. Logs carry no
transaction contents.
"""

from collections.abc import Iterable
from datetime import date, timedelta
from typing import Any

from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from ledger.domain.transfers import MAX_DAY_GAP, Leg, is_edge, match_transfers
from ledger.models import Transaction, TransferPair
from ledger.pipeline import StageContext, StageResult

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
        pairs = (
            TransferPair.objects.filter(Q(out_txn_id__in=rows) | Q(in_txn_id__in=rows))
            .select_related("out_txn__account", "in_txn__account")
            .order_by("id")
        )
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
            if _eligible(out) and _eligible(into) and is_edge(_leg(out), _leg(into)):
                counts["pairs_kept"] += 1
            else:
                remove.append(pair.id)
                taken -= {out.id, into.id}
        if remove:
            TransferPair.objects.filter(id__in=remove).delete()
            counts["pairs_removed"] = len(remove)

        legs = [_leg(r) for r in rows.values() if r.id not in taken and _eligible(r)]
        found = match_transfers(legs)
        acts = {i for i, r in rows.items() if _inside(ctx, r.booked_on)}
        made = [m for m in found.pairs if m.out_id in acts or m.in_id in acts]
        ambiguous = found.ambiguous & acts
        TransferPair.objects.bulk_create(
            TransferPair(
                out_txn_id=m.out_id,
                in_txn_id=m.in_id,
                method=TransferPair.Method.AUTO,
                confidence=m.confidence,
            )
            for m in made
        )
        counts["pairs_created"] = len(made)
        counts["ambiguous"] = len(ambiguous)

        flag = [i for i in ambiguous if rows[i].review_reason != _AMBIGUOUS]
        unflag = [
            r.id
            for r in rows.values()
            if r.id in acts and r.review_reason == _AMBIGUOUS and r.id not in ambiguous
        ]
        _set_reason(flag, needs_review=True, review_reason=_AMBIGUOUS)
        _set_reason(unflag, needs_review=False, review_reason="")
    return StageResult(NAME, ok=True, counts=counts)
