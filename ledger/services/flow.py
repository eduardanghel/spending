"""Write each booked row's flow kind and the review reason this stage owns (spec S4.6, S4.7).

The stage owns `transfer_unmatched` and nothing else: it never sets, overwrites or clears
`transfer_ambiguous`, which belongs to the transfer matcher. Logs carry no transaction
contents.
"""

from collections import Counter
from collections.abc import Collection
from dataclasses import dataclass
from datetime import timedelta

from django.db import transaction
from django.db.models import Q, QuerySet
from django.utils import timezone

from connections.models import Account, Institution
from ledger.domain.accounts import AccountType, as_account_type
from ledger.domain.flow import TRANSFER_UNMATCHED, FlowInput, classify
from ledger.domain.rules import RuleSpec, RuleTarget, first_flow_kind
from ledger.domain.transfers import MAX_DAY_GAP
from ledger.locking import DEBITS_FIRST
from ledger.models import RefundLink, Transaction, TransferPair
from ledger.pipeline import StageContext, StageResult
from ledger.services.categorise import load_rules

NAME = "flow_kind"
_INVESTING_ACCOUNTS = {Account.Type.BROKER.value, Account.Type.PENSION.value}


def _investing_names() -> dict[int, str]:
    """Case-folded names of the investing institutions, keyed by institution id.

    Marked ones, plus those with an active account where every active account is a broker
    or pension. An institution with no active account is not investing on that basis.
    """
    types: dict[int, set[str]] = {}
    for inst_id, kind in Account.objects.filter(is_active=True).values_list(
        "connection__institution_id", "type"
    ):
        types.setdefault(inst_id, set()).add(kind)
    derived = {i for i, kinds in types.items() if kinds <= _INVESTING_ACCOUNTS}
    found = Institution.objects.filter(Q(is_investing=True) | Q(id__in=derived))
    return {i.id: i.name.casefold() for i in found}


def _considered(ctx: StageContext) -> Q:
    # The transfers stage pairs and unpairs legs up to twice the day gap outside the
    # window, so the other leg of a changed pair must be reclassified too.
    pad = timedelta(days=2 * MAX_DAY_GAP)
    in_window = Q()
    if ctx.since is not None:
        in_window &= Q(booked_on__gte=ctx.since - pad)
    if ctx.until is not None:
        in_window &= Q(booked_on__lte=ctx.until + pad)
    # An unbounded window already covers every row, blank ones included.
    return in_window | Q(flow_kind="") if in_window else in_window


def classify_window(ctx: StageContext) -> StageResult:
    """Classify the booked, unlocked rows in the run's window, plus any with a blank kind."""
    with transaction.atomic():
        rows_qs = Transaction.objects.filter(
            _considered(ctx), status=Transaction.Status.BOOKED, flow_kind_locked=False
        )
        if ctx.connection_ids:
            rows_qs = rows_qs.filter(account__connection_id__in=ctx.connection_ids)
        counts = _classify(rows_qs)
    return StageResult(NAME, ok=True, counts=dict(counts))


def reclassify(ids: Collection[int]) -> None:
    """Give these rows now the kinds and review reason the stage would give them.

    For a caller that has just changed what decides a row's kind, such as a new pair, so
    totals are right before the next sync. Locked and unbooked rows are left alone, as the
    stage leaves them. Call it inside the caller's transaction, with the rows locked.
    """
    _classify(
        Transaction.objects.filter(
            id__in=ids, status=Transaction.Status.BOOKED, flow_kind_locked=False
        )
    )


def _classify(rows_qs: QuerySet[Transaction]) -> Counter[str]:
    """Classify the rows and write the ones whose kind or stage-owned reason changes.

    The first pass reads without locks. A pairing or refund link can commit after it, and
    the caller then sets the kinds itself, so the rows about to be written are locked
    (debits first, see `ledger.locking`) and decided again from what is there now.
    """
    names = _investing_names()
    rules = load_rules()
    related = rows_qs.select_related("account__connection__institution")
    decided = _decide(list(related), names, rules)
    changing = [i for i, d in decided.items() if d.write]
    if changing:
        locked = related.filter(id__in=changing).select_for_update(of=("self",))
        for i in changing:
            del decided[i]  # gone, booked no more or locked by Eddie: not the stage's now
        decided.update(_decide(list(locked.order_by(*DEBITS_FIRST)), names, rules))

    counts: Counter[str] = Counter(classified=0, changed=0, unmatched=0)
    writes: dict[tuple[str, str], list[int]] = {}
    for row_id, d in decided.items():
        counts[d.kind] += 1
        counts["classified"] += 1
        counts["unmatched"] += d.reason == TRANSFER_UNMATCHED
        if d.write:
            writes.setdefault((d.kind, d.action), []).append(row_id)
            counts["changed"] += 1

    now = timezone.now()
    for (kind, action), group in writes.items():
        extra: dict[str, object] = {}
        if action == "flag":
            extra = {"review_reason": TRANSFER_UNMATCHED, "needs_review": True}
        elif action == "clear":
            extra = {"review_reason": "", "needs_review": False}
        Transaction.objects.filter(id__in=group, flow_kind_locked=False).update(
            flow_kind=kind, updated_at=now, **extra
        )
    return counts


@dataclass(frozen=True)
class _Decision:
    kind: str
    reason: str
    action: str  # "keep" leaves review_reason and needs_review alone; "flag" or "clear"
    write: bool


def _decide(
    rows: list[Transaction], names: dict[int, str], rules: list[RuleSpec]
) -> dict[int, _Decision]:
    """Each row's kind and stage-owned reason, from its pairs and refund links as read now."""
    pair_type: dict[int, AccountType] = {}
    ids = [r.id for r in rows]
    pairs = TransferPair.objects.filter(Q(out_txn_id__in=ids) | Q(in_txn_id__in=ids))
    for out_id, in_id, in_type in pairs.values_list(
        "out_txn_id", "in_txn_id", "in_txn__account__type"
    ):
        pair_type[out_id] = pair_type[in_id] = as_account_type(in_type)
    refunds = set(
        RefundLink.objects.filter(refund_txn_id__in=ids).values_list("refund_txn_id", flat=True)
    )

    decided: dict[int, _Decision] = {}
    for row in rows:
        own = row.account.connection.institution_id
        investing = frozenset(n for i, n in names.items() if i != own and n)
        ruled = first_flow_kind(
            rules,
            RuleTarget(
                merchant=row.merchant or row.description,
                account_id=row.account_id,
                amount=row.amount,
            ),
        )
        kind, reason = classify(
            FlowInput(
                amount=row.amount,
                account_type=as_account_type(row.account.type),
                descriptor=row.description or row.merchant,
                hint=row.flow_hint,
                pair_in_account_type=pair_type.get(row.id),
                current_reason=row.review_reason,
                rule_kind=ruled.flow_kind if ruled is not None else "",
                is_refund=row.id in refunds,
            ),
            investing,
        )
        action = "keep"
        if reason == TRANSFER_UNMATCHED:
            if row.review_reason != TRANSFER_UNMATCHED or not row.needs_review:
                action = "flag"
        elif row.review_reason == TRANSFER_UNMATCHED:
            action = "clear"
        write = kind != row.flow_kind or action != "keep"
        decided[row.id] = _Decision(kind, reason, action, write)
    return decided
