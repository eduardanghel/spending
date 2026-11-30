"""Categorise booked rows: Eddie's rules first (spec S4.2), then the model (S4.3).

A manual or refund category is never touched here. Rows whose kind already says what they
are (transfers, debt repayments, saving and investing) lose any category that isn't manual.
Logs and results carry counts only, never transaction contents.
"""

import logging
from collections import Counter
from collections.abc import Sequence
from dataclasses import replace
from decimal import Decimal

from django.conf import settings
from django.db import transaction
from django.db.models import Q, QuerySet
from django.utils import timezone

from ledger.categoriser import Categoriser
from ledger.domain import rules as rule_domain
from ledger.domain.categorise import (
    CategoriserError,
    CategoryAnswer,
    CategoryOption,
    QueryRow,
    group_queries,
)
from ledger.domain.rules import RuleSpec, RuleTarget
from ledger.locking import DEBITS_FIRST
from ledger.models import Category, Rule, Transaction
from ledger.pipeline import StageContext, StageResult

logger = logging.getLogger(__name__)

NAME = "categorise"
CATEGORISED_KINDS = ("spend", "fee", "refund", "income", "interest")
MOVED_KINDS = ("transfer", "debt_repayment", "saving_investing")
RULE_SOURCES = (
    Transaction.CategorySource.NONE,
    Transaction.CategorySource.RULE,
    Transaction.CategorySource.MODEL,
)
_FIELDS = [
    "category",
    "category_source",
    "category_rule",
    "category_suggestion",
    "category_confidence",
    "category_review",
    "updated_at",
]
_MODEL_FIELDS = [*_FIELDS, "category_attempts"]
MAX_ATTEMPTS = 3  # failed model calls before a row waits in the inbox instead
MODEL_COUNTS = (
    "model_applied",
    "model_review",
    "model_failed",
    "bad_answer",
    "deferred",
    "no_merchant_review",
    "disabled_review",
    "exhausted_review",
)


def load_rules() -> list[RuleSpec]:
    """The active rules, in the order they are tried."""
    specs = [
        RuleSpec(
            id=r.id,
            source=r.source,
            priority=r.priority,
            merchant_regex=r.match_merchant_regex,
            merchant_exact=rule_domain.fold(r.match_merchant_exact),
            account_id=r.match_account_id,
            amount_min=r.match_amount_min,
            amount_max=r.match_amount_max,
            category_id=r.set_category_id,
            flow_kind=r.set_flow_kind,
        )
        for r in Rule.objects.filter(is_active=True)
    ]
    return rule_domain.order(specs)


def _window(ctx: StageContext) -> QuerySet[Transaction]:
    qs = Transaction.objects.filter(status=Transaction.Status.BOOKED)
    if ctx.since is not None:
        qs = qs.filter(booked_on__gte=ctx.since)
    if ctx.until is not None:
        qs = qs.filter(booked_on__lte=ctx.until)
    if ctx.connection_ids:
        qs = qs.filter(account__connection_id__in=ctx.connection_ids)
    return qs


def _clear(row: Transaction) -> None:
    row.category = None
    row.category_source = Transaction.CategorySource.NONE
    row.category_rule = None
    row.category_suggestion = None
    row.category_confidence = None
    row.category_review = False


def categorise_window(ctx: StageContext, *, categoriser: Categoriser | None = None) -> StageResult:
    """Categorise the run's window: rules, then the model for the rows rules leave.

    `categoriser=None` means the model is switched off, so every row the rules leave goes
    to the review inbox at once. See `_model_step` for what the model counts mean.
    """
    counts: Counter[str] = Counter(
        rule_applied=0, rule_cleared=0, unmatched=0, moved_cleared=0, rule_invalid=0
    )
    counts.update(dict.fromkeys(MODEL_COUNTS, 0))
    _rules_step(ctx, counts)
    _model_step(ctx, categoriser, counts)
    logger.info("categorise: %s", dict(counts))
    return StageResult(NAME, ok=True, counts=dict(counts))


def _rules_step(ctx: StageContext, counts: Counter[str]) -> None:
    """Apply rules to the window and clear categories off rows that moved kind."""
    with transaction.atomic():
        specs = load_rules()
        counts["rule_invalid"] = sum(
            1 for s in specs if s.merchant_regex and not rule_domain.compiles(s.merchant_regex)
        )
        now = timezone.now()
        changed: list[Transaction] = []

        something_to_clear = (
            Q(category__isnull=False)
            | ~Q(category_source=Transaction.CategorySource.NONE)
            | Q(category_suggestion__isnull=False)
            | Q(category_confidence__isnull=False)
            | Q(category_review=True)
        )
        candidates = Q(flow_kind__in=CATEGORISED_KINDS, category_source__in=RULE_SOURCES)
        moved = (
            Q(flow_kind__in=MOVED_KINDS)
            & ~Q(category_source=Transaction.CategorySource.MANUAL)
            & something_to_clear
        )
        # Both sorts are locked in one statement, debits first (`ledger.locking`).
        rows = _window(ctx).filter(candidates | moved).select_for_update(of=("self",))
        for row in rows.order_by(*DEBITS_FIRST):
            if row.flow_kind in MOVED_KINDS:
                _clear(row)
                row.updated_at = now
                changed.append(row)
                counts["moved_cleared"] += 1
                continue
            target = RuleTarget(
                merchant=row.merchant or row.description,
                account_id=row.account_id,
                amount=row.amount,
            )
            hit = rule_domain.first_category(specs, target)
            if hit is not None:
                if (
                    row.category_id == hit.category_id
                    and row.category_source == Transaction.CategorySource.RULE
                    and row.category_rule_id == hit.id
                    and row.category_suggestion_id is None
                    and row.category_confidence is None
                    and not row.category_review
                ):
                    continue
                row.category_id = hit.category_id
                row.category_source = Transaction.CategorySource.RULE
                row.category_rule_id = hit.id
                row.category_suggestion = None
                row.category_confidence = None
                row.category_review = False
                counts["rule_applied"] += 1
            elif row.category_source == Transaction.CategorySource.RULE:
                _clear(row)
                counts["rule_cleared"] += 1
            else:
                if row.category_source == Transaction.CategorySource.NONE:
                    counts["unmatched"] += 1
                continue
            row.updated_at = now
            changed.append(row)

        if changed:
            Transaction.objects.bulk_update(changed, _FIELDS)


def _model_step(ctx: StageContext, categoriser: Categoriser | None, counts: Counter[str]) -> None:
    """Ask the model about the rows the rules left, in batches, outside any transaction.

    Every model count is a number of rows, not of queries, so rows that share a query each
    count. `model_applied`: set at or above the confidence floor. `model_review`: below it,
    so the guess is kept as a suggestion for the inbox. `model_failed`: in a batch whose
    call failed (one attempt added). `bad_answer`: sent, but no usable answer came back
    (one attempt added), so they are asked again next run. `deferred`: not sent because the run hit
    `CATEGORISER_MAX_CALLS`. `no_merchant_review`, `disabled_review`, `exhausted_review`:
    sent to the inbox without a call because the merchant is blank, the model is off, or
    the row has used its `MAX_ATTEMPTS`. A row whose third attempt fails or gets no usable
    answer counts in both `model_failed` or `bad_answer` and in `exhausted_review`.

    No lock is held during a call. Each batch's answers are written in their own short
    transaction to rows that are still waiting, so an edit made meanwhile wins.
    """
    waiting = _window(ctx).filter(
        flow_kind__in=CATEGORISED_KINDS,
        category_source=Transaction.CategorySource.NONE,
        category_review=False,
    )
    rows = list(waiting.order_by("-booked_on", "-id"))
    if categoriser is None:
        counts["disabled_review"] += _to_review([r.id for r in rows])
        return
    spent = [r.id for r in rows if r.category_attempts >= MAX_ATTEMPTS]
    counts["exhausted_review"] += _to_review(spent)
    rows = [r for r in rows if r.category_attempts < MAX_ATTEMPTS]
    # Only the merchant is sent, never the description: it can carry names and references.
    counts["no_merchant_review"] += _to_review([r.id for r in rows if not r.merchant.strip()])
    rows = [r for r in rows if r.merchant.strip()]

    batch_size, calls_left = settings.CATEGORISER_BATCH, settings.CATEGORISER_MAX_CALLS
    floor = settings.CATEGORISER_MIN_CONFIDENCE
    for spending_side in (True, False):  # a batch never mixes signs: their options differ
        side = [_query_row(r) for r in rows if (r.amount < 0) is spending_side]
        if not side:
            continue
        queries, ref_rows = group_queries(side)
        options = _options(spend_only=spending_side)
        for start in range(0, len(queries), batch_size):
            chunk = queries[start : start + batch_size]
            if calls_left == 0:
                counts["deferred"] += sum(len(ref_rows[q.ref]) for q in chunk)
                continue
            calls_left -= 1
            batch = [replace(q, ref=f"q{i}") for i, q in enumerate(chunk)]
            batch_rows = {b.ref: ref_rows[q.ref] for b, q in zip(batch, chunk, strict=True)}
            try:
                answers = categoriser.categorise(batch, options)
            except CategoriserError as exc:
                logger.warning("categoriser call failed: %s", exc.code)
                _record_failure(batch_rows, counts)
            else:
                _apply(answers, batch_rows, {o.id for o in options}, floor, counts)


def _query_row(row: Transaction) -> QueryRow:
    return QueryRow(row.id, row.merchant, row.amount, row.currency, row.country, row.mcc)


def _options(*, spend_only: bool) -> list[CategoryOption]:
    """Child categories: the spend tree for money out, every tree for money in."""
    children = Category.objects.filter(parent__isnull=False).select_related("parent")
    if spend_only:
        children = children.filter(is_spend=True)
    return [
        CategoryOption(c.id, f"{c.parent.name} / {c.name}")  # type: ignore[union-attr]
        for c in children.order_by("parent__name", "name", "id")
    ]


def _still_waiting(ids: Sequence[int]) -> QuerySet[Transaction]:
    """The rows among `ids` that nothing else has categorised or queued meanwhile, locked
    debits first (`ledger.locking`)."""
    return (
        Transaction.objects.select_for_update(of=("self",))
        .filter(id__in=ids, category_source=Transaction.CategorySource.NONE, category_review=False)
        .order_by(*DEBITS_FIRST)
    )


def _to_review(ids: Sequence[int]) -> int:
    """Queue rows for Eddie with no suggestion. Returns how many were queued."""
    if not ids:
        return 0
    with transaction.atomic():
        now = timezone.now()
        changed = list(_still_waiting(ids))
        for row in changed:
            row.category = None
            row.category_suggestion = None
            row.category_confidence = None
            row.category_review = True
            row.updated_at = now
        Transaction.objects.bulk_update(changed, _MODEL_FIELDS)
    return len(changed)


def _record_failure(batch_rows: dict[str, list[int]], counts: Counter[str]) -> None:
    counts["model_failed"] += _add_attempt(batch_rows, counts)


def _add_attempt(batch_rows: dict[str, list[int]], counts: Counter[str]) -> int:
    """Add one attempt to rows that are still waiting, queueing for review with no
    suggestion those that reach `MAX_ATTEMPTS`. Returns how many rows changed."""
    if not batch_rows:
        return 0
    with transaction.atomic():
        now = timezone.now()
        changed = list(_still_waiting([i for ids in batch_rows.values() for i in ids]))
        for row in changed:
            row.category_attempts += 1
            if row.category_attempts >= MAX_ATTEMPTS:
                row.category_review = True
                row.category_suggestion = None
                counts["exhausted_review"] += 1
            row.updated_at = now
        Transaction.objects.bulk_update(changed, _MODEL_FIELDS)
    return len(changed)


def _apply(
    answers: Sequence[CategoryAnswer],
    batch_rows: dict[str, list[int]],
    option_ids: set[int],
    floor: Decimal,
    counts: Counter[str],
) -> None:
    """Write a batch's answers. Any categoriser is untrusted here, not only Vertex: an
    answer for a ref not in the batch or a category that wasn't offered is dropped, and
    the first usable answer for a ref wins. So is one whose category was deleted during
    the call. Rows left without a usable answer lose an attempt, as if the call failed,
    so a row the model keeps skipping still reaches the inbox."""
    usable: dict[str, CategoryAnswer] = {}
    for answer in answers:
        if answer.ref in batch_rows and answer.category_id in option_ids:
            usable.setdefault(answer.ref, answer)
    if usable:
        _write_answers(usable, batch_rows, floor, counts)
    dropped = {ref: ids for ref, ids in batch_rows.items() if ref not in usable}
    counts["bad_answer"] += sum(len(ids) for ids in dropped.values())
    _add_attempt(dropped, counts)


def _write_answers(
    usable: dict[str, CategoryAnswer],
    batch_rows: dict[str, list[int]],
    floor: Decimal,
    counts: Counter[str],
) -> None:
    """Write usable answers, dropping from `usable` any whose category no longer exists."""
    with transaction.atomic():
        # Locking the categories keeps them until commit, so the FK check can't fail then.
        wanted = {a.category_id for a in usable.values()}
        locked = Category.objects.select_for_update(of=("self",)).filter(id__in=wanted)
        live = set(locked.values_list("id", flat=True))
        for ref in [ref for ref, a in usable.items() if a.category_id not in live]:
            del usable[ref]
        by_row = {row_id: a for ref, a in usable.items() for row_id in batch_rows[ref]}
        now = timezone.now()
        changed = list(_still_waiting(list(by_row)))
        for row in changed:
            answer = by_row[row.id]
            row.category_confidence = answer.confidence
            row.category_rule = None
            if answer.confidence >= floor:
                row.category_id = answer.category_id
                row.category_source = Transaction.CategorySource.MODEL
                row.category_suggestion = None
                row.category_review = False
                counts["model_applied"] += 1
            else:
                row.category = None
                row.category_suggestion_id = answer.category_id
                row.category_review = True
                counts["model_review"] += 1
            row.updated_at = now
        Transaction.objects.bulk_update(changed, _MODEL_FIELDS)
