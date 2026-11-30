"""Link credits to the purchase they reverse, and give them its category (spec S4.5).

The stage owns `auto` refund links and the `refund` category source. It never creates or
deletes a manual link, but a manually linked refund takes its purchase's category like any
other. A manual category and a locked kind are never touched. A row locked as `refund` is
still a candidate, because Eddie has said it is one. A linked row becomes `refund` here,
the same kind the flow-kind stage gives any linked row, so totals are right before the next
run. Every row the run writes or copies from is locked up front in one statement, debits
first, so purchases come before their refunds, the order an edit to a purchase takes them
in (`ledger.locking`). So a run and an edit never deadlock, and the category copied is
never one an edit is changing. Only refunds in a
purchase's own currency use up its room: a manual link across currencies would otherwise
subtract euros from pence. Logs and results carry counts only, never transaction contents.
"""

import logging
from collections import Counter
from collections.abc import Collection
from datetime import date, timedelta

from django.db import transaction
from django.db.models import F, Q, QuerySet
from django.utils import timezone

from ledger.domain.flow import DEBT_REPAYMENT, INCOME, REFUND, SPEND, TRANSFER_UNMATCHED
from ledger.domain.refunds import WINDOW_DAYS, Purchase, RefundCandidate, link_refunds
from ledger.locking import DEBITS_FIRST
from ledger.models import RefundLink, Transaction, TransferPair
from ledger.pipeline import StageContext, StageResult

logger = logging.getLogger(__name__)

NAME = "refunds"
_AUTO = TransferPair.Method.AUTO
_MANUAL = TransferPair.Method.MANUAL
_REFUND_SOURCE = Transaction.CategorySource.REFUND
_FIELDS = [
    "flow_kind",
    "review_reason",
    "needs_review",
    "category",
    "category_source",
    "category_rule",
    "category_suggestion",
    "category_confidence",
    "category_review",
    "updated_at",
]


def _window(ctx: StageContext) -> QuerySet[Transaction]:
    qs = Transaction.objects.all()
    if ctx.since is not None:
        qs = qs.filter(booked_on__gte=ctx.since)
    if ctx.until is not None:
        qs = qs.filter(booked_on__lte=ctx.until)
    if ctx.connection_ids:
        qs = qs.filter(account__connection_id__in=ctx.connection_ids)
    return qs


def _candidates(ctx: StageContext) -> QuerySet[Transaction]:
    """Credits that may be refunds: S4.5's list, minus rows Eddie linked by hand.

    A locked kind is Eddie's word, so a row locked as anything but `refund` is left out.
    """
    kinds = Q(flow_kind__in=(REFUND, INCOME)) | Q(
        flow_kind=DEBT_REPAYMENT, review_reason=TRANSFER_UNMATCHED
    )
    return (
        _window(ctx)
        .filter(
            kinds,
            status=Transaction.Status.BOOKED,
            amount__gt=0,
            amount_reporting__isnull=False,
            transfer_out__isnull=True,
            transfer_in__isnull=True,
        )
        .exclude(Q(flow_kind_locked=True) & ~Q(flow_kind=REFUND))
        .exclude(merchant__regex=r"^\s*$")
        .exclude(refund_of__method=_MANUAL)
    )


def _purchases_near(credits: Collection[tuple[int, str, date]]) -> Q:
    """Purchases that credits booked in these (account, currency, day)s may refund."""
    dates = [day for _, _, day in credits]
    same_place = Q()
    for account_id, currency in {(a, c) for a, c, _ in credits}:
        same_place |= Q(account_id=account_id, currency=currency)
    return same_place & Q(
        status=Transaction.Status.BOOKED,
        flow_kind=SPEND,
        amount__lt=0,
        booked_on__gte=min(dates) - timedelta(days=WINDOW_DAYS),
        booked_on__lte=max(dates),
    )


def _set_category(row: Transaction, purchase: Transaction) -> bool:
    """Give a linked refund its purchase's category. Returns whether anything changed."""
    if row.category_source == Transaction.CategorySource.MANUAL:
        return False
    if purchase.category_id is None:
        # Nothing to copy: leave the row to the categoriser, dropping a stale copy.
        return _clear_category(row)
    want = (purchase.category_id, _REFUND_SOURCE, None, None, None, False)
    have = (
        row.category_id,
        row.category_source,
        row.category_rule_id,
        row.category_suggestion_id,
        row.category_confidence,
        row.category_review,
    )
    if have == want:
        return False
    row.category_id = purchase.category_id
    row.category_source = _REFUND_SOURCE
    row.category_rule = None
    row.category_suggestion = None
    row.category_confidence = None
    row.category_review = False
    return True


def _clear_category(row: Transaction) -> bool:
    """Drop a category this stage wrote, so the categoriser decides the row again."""
    if row.category_source != _REFUND_SOURCE:
        return False
    row.category = None
    row.category_source = Transaction.CategorySource.NONE
    return True


def _set_refund_kind(row: Transaction) -> bool:
    changed = row.flow_kind != REFUND
    row.flow_kind = REFUND
    if row.review_reason == TRANSFER_UNMATCHED:
        row.review_reason = ""
        row.needs_review = False
        changed = True
    return changed


def follow_purchases(purchase_ids: Collection[int], *, among: Collection[int] | None = None) -> int:
    """Give each purchase's linked refunds its category again, as this stage would.

    For an edit that changed the purchases' categories, run in its transaction after the
    purchases are locked, so the refunds move with them instead of waiting for a sync. A
    manual category is kept, and any other is replaced, just as `link_window` does. The
    refunds are locked debits first (`ledger.locking`). A caller that locked the refunds
    with the purchases passes those ids as `among`, and a refund outside them, linked
    since, is left to the next run. Returns how many changed.
    """
    if not purchase_ids:
        return 0
    refunds = Transaction.objects.filter(refund_of__original_txn_id__in=purchase_ids)
    if among is not None:
        refunds = refunds.filter(id__in=list(among))
    rows = list(
        refunds.exclude(category_source=Transaction.CategorySource.MANUAL)
        .annotate(purchase_id=F("refund_of__original_txn_id"))
        .select_for_update(of=("self",))
        .order_by(*DEBITS_FIRST)
    )
    if not rows:
        return 0
    purchases = Transaction.objects.in_bulk({r.purchase_id for r in rows})
    changed = [r for r in rows if _set_category(r, purchases[r.purchase_id])]
    now = timezone.now()
    for row in changed:
        row.updated_at = now
    if changed:
        Transaction.objects.bulk_update(changed, _FIELDS)
    return len(changed)


def auto_refunds_of(purchase_ids: Collection[int]) -> list[int]:
    """The ids of the refunds auto-linked to these purchases, read without a lock.

    For a caller about to lock credits of its own with the purchases: it locks these with
    them in one statement, debits first (`ledger.locking`), before `unlink_from`. Read
    again once the purchases are locked, it can't change until the caller commits, since
    the stage links a refund only to a purchase it holds.
    """
    return list(
        RefundLink.objects.filter(original_txn_id__in=purchase_ids, method=_AUTO).values_list(
            "refund_txn_id", flat=True
        )
    )


def refunded_by(refund_ids: Collection[int]) -> list[int]:
    """The ids of the purchases these rows are linked to as refunds, read without a lock.

    For a caller about to lock the rows: it locks these purchases with them in one
    statement, debits first (`ledger.locking`), before `unlink_refunds`.
    """
    return list(
        RefundLink.objects.filter(refund_txn_id__in=refund_ids).values_list(
            "original_txn_id", flat=True
        )
    )


def unlink_refunds(refund_ids: Collection[int]) -> list[int]:
    """Drop the auto links that make these rows refunds, and the categories they gave.

    For a caller that has just made the rows something that is no refund, such as a
    transfer leg, with the rows and their purchases locked. Like `unlink_from`, it doesn't
    wait for a refunds run, whose window may never cover the rows again: until then the
    stale link would use up its purchase's room. Returns the purchases' ids, so the caller
    can give them the kinds they have now.
    """
    links = RefundLink.objects.filter(refund_txn_id__in=refund_ids, method=_AUTO)
    pairs = list(links.values_list("refund_txn_id", "original_txn_id"))
    if not pairs:
        return []
    links.delete()
    # Only the copied category goes, so the categoriser decides the row again.
    Transaction.objects.filter(
        id__in=[refund_id for refund_id, _ in pairs], category_source=_REFUND_SOURCE
    ).update(
        category=None, category_source=Transaction.CategorySource.NONE, updated_at=timezone.now()
    )
    return [original_id for _, original_id in pairs]


def hold_for_link(refund_id: int, original_id: int, *, link_id: int | None = None) -> set[int]:
    """Lock both rows of a refund link about to be saved, and say which are transfer legs.

    A link on a transfer leg is never right, and a pairing may be committing as the link is
    saved. Under these locks, taken debits first as a pairing takes them, neither can
    happen unseen: whichever comes second waits and then sees the first. Call it inside the
    transaction that saves the link. An edit of an existing link passes `link_id`, and the
    link is locked after its rows, the order `link_window` takes them in, so the two never
    deadlock. Returns the ids of the rows that are in a pair.
    """
    ids = [refund_id, original_id]
    list(
        Transaction.objects.filter(id__in=ids)
        .select_for_update()
        .order_by(*DEBITS_FIRST)
        .values_list("id", flat=True)
    )
    if link_id is not None:
        list(RefundLink.objects.filter(id=link_id).select_for_update().values_list("id"))
    paired = TransferPair.objects.filter(Q(out_txn_id__in=ids) | Q(in_txn_id__in=ids))
    return {i for pair in paired.values_list("out_txn_id", "in_txn_id") for i in pair} & set(ids)


def unlink_from(purchase_ids: Collection[int], *, among: Collection[int]) -> list[int]:
    """Drop the auto links of refunds to these purchases, and the categories they gave.

    For a caller that has just made the purchases something a refund can't reverse, such
    as a transfer leg, inside its transaction after the purchases are locked. This stage
    would drop the links itself, but only for refunds inside its window, so an older one
    would stay linked for good. The caller locks the refunds with the purchases in one
    statement, debits first (`ledger.locking`), from `auto_refunds_of`, and passes the ids
    it holds as `among`. Only those are locked again here, which never waits, so the caller
    must first refuse to go on if a refund outside them was linked since its read. Returns
    their ids, so the caller can give them the kinds they have now that they are no refund.
    """
    if not purchase_ids:
        return []
    refunds = list(
        Transaction.objects.filter(
            refund_of__original_txn_id__in=purchase_ids,
            refund_of__method=_AUTO,
            id__in=list(among),
        )
        .select_for_update(of=("self",))
        .order_by(*DEBITS_FIRST)
    )
    if not refunds:
        return []
    ids = [r.id for r in refunds]
    RefundLink.objects.filter(
        refund_txn_id__in=ids, original_txn_id__in=purchase_ids, method=_AUTO
    ).delete()
    changed = [r for r in refunds if _clear_category(r)]
    now = timezone.now()
    for row in changed:
        row.updated_at = now
    if changed:
        Transaction.objects.bulk_update(changed, _FIELDS)
    return ids


def link_window(ctx: StageContext) -> StageResult:
    """Link the window's refunds, refresh the links it already has and drop stale ones."""
    counts: Counter[str] = Counter(linked=0, kept=0, removed=0, cleared=0)
    with transaction.atomic():
        # Every row the run may write or copy from is locked in one statement, debits first
        # (`ledger.locking`): the purchases the candidates, as read now, may refund, those
        # already linked to a refund in the window, and the window's candidates, linked
        # refunds and copied categories. A row that only qualifies after this is left alone.
        seen = list(_candidates(ctx).values_list("account_id", "currency", "booked_on"))
        linked_to = RefundLink.objects.filter(refund_txn__in=_window(ctx))
        wanted = Q(id__in=list(linked_to.values_list("original_txn_id", flat=True)))
        if seen:
            wanted |= _purchases_near(seen)
        in_window = _window(ctx).filter(
            Q(id__in=_candidates(ctx).values("id"))
            | Q(refund_of__isnull=False)
            | Q(category_source=_REFUND_SOURCE)
        )
        locked = {
            r.id: r
            for r in Transaction.objects.filter(wanted | Q(id__in=in_window.values("id")))
            .select_for_update(of=("self",))
            .order_by(*DEBITS_FIRST)
        }
        rows = {
            i: locked[i]
            for i in _candidates(ctx).order_by("id").values_list("id", flat=True)
            if i in locked
        }
        # Every auto link whose refund is in the window is decided again by this run.
        redecided = {
            link.refund_txn_id: link
            for link in RefundLink.objects.select_for_update()
            .filter(method=_AUTO, refund_txn__in=_window(ctx))
            .order_by("id")
        }

        # Only purchases the run holds can be matched: one it didn't lock, because a
        # candidate changed after the first read, waits for the next run.
        purchases: dict[int, Transaction] = {}
        if rows:
            near = _purchases_near([(r.account_id, r.currency, r.booked_on) for r in rows.values()])
            nearby = Transaction.objects.filter(near).values_list("id", flat=True)
            purchases = {i: locked[i] for i in nearby if i in locked}
        used: Counter[int] = Counter()
        for original_id, refund_id, amount in RefundLink.objects.filter(
            original_txn_id__in=purchases, refund_txn__currency=F("original_txn__currency")
        ).values_list("original_txn_id", "refund_txn_id", "refund_txn__amount"):
            if refund_id not in redecided:
                used[original_id] += amount

        links = link_refunds(
            [
                RefundCandidate(r.id, r.account_id, r.booked_on, r.amount, r.currency, r.merchant)
                for r in rows.values()
            ],
            [
                Purchase(
                    p.id, p.account_id, p.booked_on, p.amount, p.currency, p.merchant, used[p.id]
                )
                for p in purchases.values()
            ],
        )

        # A manual link stays as Eddie made it, but its refund nets in its purchase's category.
        manual = list(
            RefundLink.objects.filter(method=_MANUAL, refund_txn__in=_window(ctx)).values_list(
                "refund_txn_id", "original_txn_id"
            )
        )
        # The category is copied from the purchase as locked, so it is the current one. A
        # manual link's purchase that isn't locked, because the link was made after the
        # first read, would be a debit locked after credits, and may be gone: it waits.
        sources = {
            i: locked[i]
            for i in set(links.values()) | {original_id for _, original_id in manual}
            if i in locked
        }
        for refund_id, original_id in [*sorted(links.items()), *manual]:
            if original_id not in sources:
                logger.debug(
                    "refunds: purchase %s of refund %s isn't locked", original_id, refund_id
                )
        links = {r: o for r, o in links.items() if o in sources}
        manual = [(r, o) for r, o in manual if o in sources]

        now = timezone.now()
        changed: dict[int, Transaction] = {}
        stale = [link for refund_id, link in redecided.items() if refund_id not in links]
        for link in stale:
            link.delete()
            counts["removed"] += 1
            row = locked.get(link.refund_txn_id)
            if row is not None and _clear_category(row):
                changed[row.id] = row
        for refund_id, original_id in sorted(links.items()):
            row = rows[refund_id]
            old = redecided.get(refund_id)
            if old is None:
                RefundLink.objects.create(
                    refund_txn_id=refund_id, original_txn_id=original_id, method=_AUTO
                )
                counts["linked"] += 1
            elif old.original_txn_id != original_id:
                old.original_txn_id = original_id
                old.save(update_fields=["original_txn"])
                counts["linked"] += 1
            else:
                counts["kept"] += 1
            kind_changed = _set_refund_kind(row)
            if _set_category(row, sources[original_id]) or kind_changed:
                changed[row.id] = row

        for refund_id, original_id in manual:
            row = locked.get(refund_id)
            if row is not None and _set_category(row, sources[original_id]):
                changed[row.id] = row

        # A refund whose purchase was deleted lost its link with it: drop the copied category.
        orphans = (
            _window(ctx)
            .filter(category_source=_REFUND_SOURCE, refund_of__isnull=True)
            .exclude(id__in=changed)
            .order_by("id")
            .values_list("id", flat=True)
        )
        for row in [locked[i] for i in orphans if i in locked]:
            _clear_category(row)
            changed[row.id] = row
            counts["cleared"] += 1

        for row in changed.values():
            row.updated_at = now
        if changed:
            Transaction.objects.bulk_update(list(changed.values()), _FIELDS)
    logger.info("refunds: %s", dict(counts))
    return StageResult(NAME, ok=True, counts=dict(counts))
