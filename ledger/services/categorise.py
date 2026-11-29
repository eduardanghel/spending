"""Apply Eddie's rules to booked rows' categories (spec S4.2).

A manual or refund category is never touched here. Rows whose kind already says what they
are (transfers, debt repayments, saving and investing) lose any category that isn't manual.
Logs and results carry counts only, never transaction contents.
"""

import logging
from collections import Counter

from django.db import transaction
from django.db.models import Q, QuerySet
from django.utils import timezone

from ledger.domain import rules as rule_domain
from ledger.domain.rules import RuleSpec, RuleTarget
from ledger.models import Rule, Transaction
from ledger.pipeline import StageContext, StageResult

logger = logging.getLogger(__name__)

NAME = "categorise"
CATEGORISED_KINDS = ("spend", "fee", "refund", "income", "interest")
MOVED_KINDS = ("transfer", "debt_repayment", "saving_investing")
_RULE_SOURCES = (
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


def categorise_window(ctx: StageContext) -> StageResult:
    """Apply rules to the run's window and clear categories off rows that moved kind."""
    counts: Counter[str] = Counter(
        rule_applied=0, rule_cleared=0, unmatched=0, moved_cleared=0, rule_invalid=0
    )
    with transaction.atomic():
        specs = load_rules()
        counts["rule_invalid"] = sum(
            1 for s in specs if s.merchant_regex and not rule_domain.compiles(s.merchant_regex)
        )
        now = timezone.now()
        changed: list[Transaction] = []

        candidates = _window(ctx).filter(
            flow_kind__in=CATEGORISED_KINDS, category_source__in=_RULE_SOURCES
        )
        for row in candidates.select_for_update(of=("self",)):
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

        something_to_clear = (
            Q(category__isnull=False)
            | ~Q(category_source=Transaction.CategorySource.NONE)
            | Q(category_suggestion__isnull=False)
            | Q(category_confidence__isnull=False)
            | Q(category_review=True)
        )
        moved = (
            _window(ctx)
            .filter(flow_kind__in=MOVED_KINDS)
            .exclude(category_source=Transaction.CategorySource.MANUAL)
            .filter(something_to_clear)
        )
        for row in moved.select_for_update(of=("self",)):
            _clear(row)
            row.updated_at = now
            changed.append(row)
            counts["moved_cleared"] += 1

        if changed:
            Transaction.objects.bulk_update(changed, _FIELDS)
    logger.info("categorise: %s", dict(counts))
    return StageResult(NAME, ok=True, counts=dict(counts))
