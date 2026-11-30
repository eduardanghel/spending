"""Resolve review items on transactions, and learn rules from the choices (spec S4.4).

Each resolution is one transaction that locks the rows it changes. By default a row that
is no longer waiting raises `ReviewStale`, so a resolution sent twice changes nothing the
second time. Callers editing a row outside the inbox pass `require_pending=False`. Logs and
errors carry ids only, never transaction contents.
"""

import logging
from collections.abc import Collection, Mapping
from decimal import Decimal
from typing import cast

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q, QuerySet
from django.utils import timezone

from ledger.domain.learning import LearnedState, learn
from ledger.domain.links import Leg, transfer_pair_errors
from ledger.domain.rules import RuleSpec, RuleTarget, first_category, fold
from ledger.locking import DEBITS_FIRST
from ledger.models import (
    Category,
    FlowKind,
    RefundLink,
    Rule,
    Transaction,
    TransferPair,
    Trip,
)
from ledger.services.categorise import CATEGORISED_KINDS, RULE_SOURCES, load_rules
from ledger.services.flow import reclassify
from ledger.services.refunds import (
    auto_refunds_of,
    follow_purchases,
    refunded_by,
    unlink_from,
    unlink_refunds,
)
from spending.errors import SafeError

logger = logging.getLogger(__name__)

# What `fold` treats as a gap between words: str.split's whitespace among ASCII characters.
ASCII_SPACE = "\t\n\x0b\x0c\r\x1c\x1d\x1e\x1f "
# Every other character that can vanish into ASCII under `fold`: it casefolds to ASCII
# letters (the sharp s, the long s, ligatures, the Kelvin sign) or is a gap between words.
# A test recomputes both from the running Python's Unicode tables.
FOLDS_INTO_ASCII = (
    "\x85\xa0\xdf\u017f\u1680\u1e9e\u212a"  # NEL, NBSP, sharp s, long s, ..., Kelvin
    "\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a"  # spaces
    "\u2028\u2029\u202f\u205f\u3000"  # line and paragraph separators, more spaces
    "\ufb00\ufb01\ufb02\ufb03\ufb04\ufb05\ufb06"  # ff, fi, fl, ffi, ffl, long st, st
)
_NOT_ASCII = r"[^\x01-\x7f]"

# set_kind is "not a transfer": a transfer is made by pairing, so it can't be chosen here.
SETTABLE_KINDS = frozenset(k.value for k in FlowKind) - {FlowKind.TRANSFER.value}


class ReviewStale(SafeError):
    """The item was already resolved, or its row is gone. The message holds ids only."""


class KindLockedSince(SafeError):
    """A save would unlock a kind that was locked after the form opened. Ids only."""


class TripMissing(ValidationError):
    """The chosen trip doesn't exist, most likely because the trips stage just deleted it.

    Still a `ValidationError`, so the API answers 400, but one the admin can catch alone.
    """


def _locked(txn_id: int) -> Transaction:
    row = Transaction.objects.select_for_update().filter(id=txn_id).order_by(*DEBITS_FIRST).first()
    if row is None:
        raise ReviewStale(f"transaction {txn_id} not found")
    return row


def set_category(
    txn_id: int, category_id: int, *, apply_to_similar: bool = False, require_pending: bool = True
) -> int:
    """Give a row Eddie's category and learn from it. Returns how many rows changed.

    With `apply_to_similar`, every other row the categorise stage would handle that has the
    same folded merchant gets the category too, through the learned rule, unless a manual
    rule claims it first. Manual and refund categories are never touched, but the refunds
    linked to a row that changed take its new category, as the refunds stage would give it.

    Every row it may change is locked in one statement, debits first (`ledger.locking`),
    before anything is written. A row that only became similar, or a refund only linked,
    after that read isn't locked, so it is left to the next sync.
    """
    with transaction.atomic():
        first = Transaction.objects.filter(id=txn_id).values_list("merchant", flat=True).first()
        if first is None:
            raise ReviewStale(f"transaction {txn_id} not found")
        merchant = fold(first)
        ids = {txn_id}
        if apply_to_similar and merchant:
            ids.update(_similar(txn_id, merchant).values_list("id", flat=True))
        ids.update(
            Transaction.objects.filter(refund_of__original_txn_id__in=ids).values_list(
                "id", flat=True
            )
        )
        locked = {
            r.id: r
            for r in Transaction.objects.select_for_update()
            .filter(id__in=ids)
            .order_by(*DEBITS_FIRST)
        }
        row = locked.get(txn_id)
        if row is None:
            raise ReviewStale(f"transaction {txn_id} not found")
        if require_pending and not row.category_review:
            raise ReviewStale(f"transaction {txn_id} is not waiting for a category")
        if not Category.objects.filter(id=category_id).exists():
            raise ValidationError({"category": "This category does not exist."}, code="invalid")

        row.category_id = category_id
        row.category_source = Transaction.CategorySource.MANUAL
        row.category_rule = None
        row.category_suggestion = None
        row.category_confidence = None
        row.category_review = False
        row.save(
            update_fields=[
                "category",
                "category_source",
                "category_rule",
                "category_suggestion",
                "category_confidence",
                "category_review",
                "updated_at",
            ]
        )
        follow_purchases([row.id], among=locked.keys())

        merchant = fold(row.merchant)
        if not merchant:
            return 1  # a blank merchant teaches nothing, and so has nothing to apply
        rule = _learn(merchant, category_id, force=apply_to_similar)
        changed = 1
        if apply_to_similar:
            changed += _apply_to_similar(row, merchant, rule, locked.keys())
        logger.info("review: set_category txn=%s rule=%s changed=%s", txn_id, rule.id, changed)
        return changed


def _learn(merchant: str, category_id: int, *, force: bool) -> Rule:
    """Create or update the learned rule for a folded merchant. Manual rules are left alone.

    `force` is "apply to similar": Eddie has said every such row is this category, which
    counts as the second choice in a row, so a pending switch happens at once. It also turns
    a disabled rule back on, because the stage loads only active rules and would otherwise
    clear every row just pointed at it. A single choice leaves a disabled rule off.
    """
    rule = (
        Rule.objects.select_for_update()
        .filter(source=Rule.Source.LEARNED, match_merchant_exact=merchant)
        .first()
    )
    state = None
    if rule is not None and rule.set_category_id is not None:
        state = LearnedState(rule.set_category_id, rule.confirmations, rule.pending_category_id)
    new = learn(state, category_id)
    if force and new.category_id != category_id:
        new = learn(new, category_id)

    if rule is None:
        return Rule.objects.create(
            source=Rule.Source.LEARNED,
            match_merchant_exact=merchant,
            set_category_id=new.category_id,
            priority=0,
            confirmations=new.confirmations,
            pending_category_id=new.pending_category_id,
        )
    rule.set_category_id = new.category_id
    rule.confirmations = new.confirmations
    rule.pending_category_id = new.pending_category_id
    fields = ["set_category", "confirmations", "pending_category"]
    if force and not rule.is_active:
        rule.is_active = True
        fields.append("is_active")
    rule.save(update_fields=fields)
    return rule


def _may_fold_to(merchant: str) -> Q:
    """Rows whose merchant might fold to `merchant`: every one that does, and a few more.

    Postgres can't casefold as Python does, so this only narrows the rows to lock and fold.
    An ASCII merchant matches without regard to ASCII case, with any run of whitespace
    between the words. A merchant with other characters can fold to an ASCII one only when
    each of them folds into ASCII, so only those are added. A merchant that isn't ASCII
    can't come from an ASCII one, so then every row with other characters is a candidate.
    """
    if not merchant.isascii():
        return Q(merchant__regex=_NOT_ASCII)
    gap = f"[{ASCII_SPACE}]"
    # In a Postgres regex a backslash before a character that isn't a letter or digit
    # makes it literal, so every word matches only itself.
    words = ["".join(c if c.isalnum() else "\\" + c for c in w) for w in merchant.split(" ")]
    pattern = f"^{gap}*{f'{gap}+'.join(words)}{gap}*$"
    only_folds_into_ascii = Q(merchant__regex=_NOT_ASCII) & ~Q(
        merchant__regex=rf"[^\x01-\x7f{FOLDS_INTO_ASCII}]"
    )
    return Q(merchant__iregex=pattern) | only_folds_into_ascii


def _similar(txn_id: int, merchant: str) -> QuerySet[Transaction]:
    """Stage-owned rows other than `txn_id` that may share the folded merchant."""
    return (
        Transaction.objects.filter(
            _may_fold_to(merchant),
            status=Transaction.Status.BOOKED,
            flow_kind__in=CATEGORISED_KINDS,
            category_source__in=RULE_SOURCES,
        )
        .exclude(id=txn_id)
        .exclude(merchant="")
    )


def _apply_to_similar(row: Transaction, merchant: str, rule: Rule, locked: Collection[int]) -> int:
    """Point the stage-owned rows with this folded merchant at the learned rule.

    A row goes only where the categorise stage would put it. One that a manual rule
    claims first is left alone, because the next run would move it straight back. Only
    rows among `locked`, which `set_category` holds, are changed, and they are read again
    now that they are. The exact check is `fold`, in Python.
    """
    candidates = (
        _similar(row.id, merchant)
        .filter(id__in=list(locked))
        .only("id", "merchant", "account_id", "amount")
        .order_by(*DEBITS_FIRST)
    )
    specs = load_rules()
    # Folding happens in Python: Postgres has no casefold that matches str.casefold.
    ids = [
        r.id
        for r in candidates
        if fold(r.merchant) == merchant and _stage_rule(specs, r) == rule.id
    ]
    if not ids:
        return 0
    changed = Transaction.objects.filter(id__in=ids).update(
        category_id=rule.set_category_id,
        category_source=Transaction.CategorySource.RULE,
        category_rule=rule,
        category_suggestion=None,
        category_confidence=None,
        category_review=False,
        updated_at=timezone.now(),
    )
    follow_purchases(ids, among=locked)
    return changed


def _stage_rule(specs: list[RuleSpec], row: Transaction) -> int | None:
    """The id of the rule the categorise stage would give this row, as `_rules_step` does."""
    target = RuleTarget(
        merchant=row.merchant or row.description, account_id=row.account_id, amount=row.amount
    )
    hit = first_category(specs, target)
    return None if hit is None else hit.id


def pair_with(txn_id: int, other_id: int, *, require_pending: bool = True) -> None:
    """Pair two rows as a manual transfer and give both legs the kinds the pair implies.

    The kinds come from the flow-kind stage's own classification, in this transaction, so
    totals leave the legs out at once rather than after the next sync, and the stage then
    changes nothing. Both legs must be booked. Pairing is Eddie's newest decision, so it
    clears an earlier "not a transfer" lock on either leg; otherwise one leg would stay
    counted as spend. The legs are locked debit first, as the flow-kind stage locks them.

    A transfer leg is no purchase, so the auto links of its refunds are dropped and the
    refunds take the kinds they have without them. Nor is it a refund, so a leg's own auto
    link goes too, freeing its purchase's room for another refund. The refunds and those
    purchases are locked with the legs, debits first, as `ledger.locking` orders any
    statement that locks both sorts, so the refunds stage can't relink them meanwhile. A
    refund the stage linked after the first read isn't held, so the pairing is refused as
    stale. A link Eddie made by hand on either leg is his decision, so the pairing is
    refused rather than undoing it. The admin locks a link's rows the same way before
    saving it (`hold_for_link`), so a hand link can't slip in while a pairing commits.
    """
    with transaction.atomic():
        # The refunds are credits and the purchases debits, so they are locked with the
        # legs in one statement. Locked after the legs, they would be out of order.
        refunds = auto_refunds_of([txn_id, other_id])
        refunded = refunded_by([txn_id, other_id])
        held = {
            r.id: r
            for r in Transaction.objects.select_for_update()
            .filter(id__in=[txn_id, other_id, *refunds, *refunded])
            .order_by(*DEBITS_FIRST)
        }
        rows = {i: held[i] for i in (txn_id, other_id) if i in held}
        for wanted in (txn_id, other_id):
            if wanted not in rows:
                raise ReviewStale(f"transaction {wanted} not found")
        row, other = rows[txn_id], rows[other_id]
        if require_pending and not row.review_reason:
            raise ReviewStale(f"transaction {txn_id} is not waiting for a transfer")
        if row.id == other.id:
            raise ValidationError("A transaction can't be paired with itself.", code="invalid")
        if any(r.status != Transaction.Status.BOOKED for r in (row, other)):
            raise ValidationError("Only booked transactions can be paired.", code="invalid")

        out, into = (row, other) if row.amount < 0 else (other, row)
        errors = transfer_pair_errors(
            Leg(out.account_id, out.amount), Leg(into.account_id, into.amount)
        )
        if errors:
            raise ValidationError(errors, code="invalid")
        paired = TransferPair.objects.filter(Q(out_txn_id__in=rows) | Q(in_txn_id__in=rows))
        if paired.exists():
            raise ValidationError("A transaction is already in a transfer pair.", code="invalid")
        _refuse_hand_links(list(rows))
        # Read again under the legs' locks: the refunds stage may have linked a leg since
        # the first read. Its purchase isn't held, and locking it now would break the order.
        if set(refunded_by(list(rows))) - held.keys():
            raise ReviewStale(f"a refund link on {txn_id} or {other_id} changed while pairing")

        if not set(auto_refunds_of(list(rows))) <= held.keys():
            # The stage linked a refund after the read. Locking it now would take a credit
            # after the incoming leg, out of order, and leaving it linked could last for
            # good, so the pairing waits for Eddie to try again.
            raise ReviewStale(f"a refund was linked to transaction {txn_id} or {other_id}")

        TransferPair.objects.create(
            out_txn=out, in_txn=into, method=TransferPair.Method.MANUAL, confidence=Decimal("1")
        )
        Transaction.objects.filter(id__in=rows).update(
            review_reason="", needs_review=False, flow_kind_locked=False, updated_at=timezone.now()
        )
        unlinked = unlink_from(list(rows), among=held)
        freed = unlink_refunds(list(rows))
        reclassify([*rows, *unlinked, *freed])
        logger.info(
            "review: pair_with out=%s in=%s unlinked=%s freed=%s",
            out.id,
            into.id,
            len(unlinked),
            len(freed),
        )


def _refuse_hand_links(leg_ids: list[int]) -> None:
    """Refuse a pairing if either leg has a refund link Eddie made by hand.

    A transfer reverses no purchase and is no refund, so the link would have to go, and it's
    his decision. The message names the link, so he can find it in the admin.
    """
    manual = TransferPair.Method.MANUAL
    links = RefundLink.objects.filter(
        Q(original_txn_id__in=leg_ids) | Q(refund_txn_id__in=leg_ids), method=manual
    ).order_by("id")
    for link in links[:1]:
        if link.original_txn_id in leg_ids:
            what = f"Transaction {link.original_txn_id} has a refund linked by hand"
        else:
            what = f"Transaction {link.refund_txn_id} is linked by hand as a refund"
        raise ValidationError(
            f"{what} (refund link {link.id}). Remove that link in the admin before pairing "
            "it as a transfer.",
            code="invalid",
        )


def set_kind(txn_id: int, kind: str, *, require_pending: bool = True) -> None:
    """Fix a row's flow kind by hand ("not a transfer") and lock it against the stages."""
    with transaction.atomic():
        row = _locked(txn_id)
        if require_pending and not row.review_reason:
            raise ReviewStale(f"transaction {txn_id} is not waiting for a transfer")
        if kind not in SETTABLE_KINDS:
            raise ValidationError(
                {"kind": "Choose a flow kind other than transfer."}, code="invalid"
            )
        row.flow_kind = kind
        row.flow_kind_locked = True
        row.review_reason = ""
        row.needs_review = False
        row.save(
            update_fields=[
                "flow_kind",
                "flow_kind_locked",
                "review_reason",
                "needs_review",
                "updated_at",
            ]
        )
        logger.info("review: set_kind txn=%s", txn_id)


def set_trip(txn_id: int, trip_id: int | None) -> None:
    """Put a row on a trip, or take it off one, and lock it against the trips stage."""
    with transaction.atomic():
        row = _locked(txn_id)
        if trip_id is not None and not Trip.objects.filter(id=trip_id).exists():
            raise TripMissing({"trip": "This trip does not exist."}, code="invalid")
        row.trip_id = trip_id
        row.trip_locked = True
        row.save(update_fields=["trip", "trip_locked", "updated_at"])
        logger.info("review: set_trip txn=%s", txn_id)


def edit_transaction(
    txn_id: int, changes: Mapping[str, object], *, lock_shown: bool = False
) -> None:
    """Write only the fields Eddie changed in the admin onto the row as it is now.

    `changes` is keyed by attribute name, so a foreign key is its id (`trip_id`). A form
    opened before a sync still shows the values the sync has since replaced, so writing
    back only the changed ones keeps the sync's. A new trip or kind goes through `set_trip`
    or `set_kind`, as in the API, which lock it and clear the transfer item. Unticking the
    matching lock in the same save wins, and then the plain values stand. A new category
    becomes Eddie's, as in `set_category`, and a cleared one goes back to the stages.

    A blank kind with the lock left as it was hands the row back to the next sync unlocked.
    `lock_shown` is the kind lock the form showed. If the row's lock has changed since, a
    kind was set in the meantime that Eddie never saw, so `KindLockedSince` is raised and
    nothing is saved.
    """
    plain = dict(changes)
    if "category_id" in plain:
        plain.update(_category_owner(plain["category_id"]))
    hand_back = plain.get("flow_kind") == "" and "flow_kind_locked" not in plain
    if hand_back:
        plain["flow_kind_locked"] = False
    routed = {
        attname: plain.pop(attname)
        for attname, lock in (("trip_id", "trip_locked"), ("flow_kind", "flow_kind_locked"))
        if attname in plain and plain.get(lock) is not False
    }
    with transaction.atomic():
        row = _locked(txn_id)
        if hand_back and row.flow_kind_locked != lock_shown:
            raise KindLockedSince(f"transaction {txn_id} kind lock changed since the form opened")
        if plain:
            for name, value in plain.items():
                setattr(row, name, value)
            row.save(update_fields=[*plain, "updated_at"])
        if "category_id" in plain:
            follow_purchases([txn_id])
        if "trip_id" in routed:
            set_trip(txn_id, cast(int | None, routed["trip_id"]))
        if "flow_kind" in routed:
            set_kind(txn_id, cast(str, routed["flow_kind"]), require_pending=False)
        logger.info("review: edit_transaction txn=%s fields=%s", txn_id, sorted(changes))


def _category_owner(category_id: object) -> dict[str, object]:
    """Who owns a category set in the admin, and the stage leftovers it clears.

    A category Eddie picks is his, as in `set_category`, so no stage replaces it: not the
    categoriser, and not the refunds stage on a linked refund. A blank one is no choice to
    keep, so the row goes back to the stages, as a blank kind with its lock unticked does.
    Either way the rule, the model's guess and the inbox item belonged to the old category.
    """
    source = Transaction.CategorySource.NONE
    if category_id is not None:
        source = Transaction.CategorySource.MANUAL
    return {
        "category_source": source,
        "category_rule_id": None,
        "category_suggestion_id": None,
        "category_confidence": None,
        "category_review": False,
    }
