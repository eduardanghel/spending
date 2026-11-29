"""Match user rules against a transaction. Pure Python: no Django imports.

A rule can set a category, a flow kind, or both. Each field comes from the first rule, in
`order`, that matches and sets it, so two rules can both apply to one row (spec S4.2).
"""

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from functools import lru_cache

MANUAL, LEARNED = "manual", "learned"

# Who set a transaction's category. `Transaction.CategorySource` carries the same values.
SOURCE_NONE, SOURCE_RULE, SOURCE_MODEL = "", "rule", "model"
SOURCE_MANUAL, SOURCE_REFUND = "manual", "refund"


@dataclass(frozen=True, slots=True)
class RuleSpec:
    id: int
    source: str  # "manual" | "learned"
    priority: int
    merchant_regex: str  # "" = any
    merchant_exact: str  # "" = any; folded
    account_id: int | None
    amount_min: int | None  # signed minor units of the row's own currency, inclusive
    amount_max: int | None
    category_id: int | None
    flow_kind: str  # "" = doesn't set


@dataclass(frozen=True, slots=True)
class RuleTarget:
    merchant: str  # merchant, else description, as stored
    account_id: int
    amount: int


def fold(text: str) -> str:
    """Casefold and collapse runs of whitespace."""
    return " ".join(text.casefold().split())


@lru_cache(maxsize=512)
def _compile(pattern: str) -> re.Pattern[str] | None:
    try:
        return re.compile(pattern, re.IGNORECASE)
    except re.error:
        return None


def compiles(pattern: str) -> bool:
    """True when the pattern is a valid regex."""
    return _compile(pattern) is not None


def order(rules: Iterable[RuleSpec]) -> list[RuleSpec]:
    """Manual before learned, then higher priority first, then lower id."""
    return sorted(rules, key=lambda r: (r.source != MANUAL, -r.priority, r.id))


def matches(rule: RuleSpec, target: RuleTarget) -> bool:
    """True when every condition the rule sets holds. A bad regex never matches."""
    if rule.account_id is not None and rule.account_id != target.account_id:
        return False
    if rule.amount_min is not None and target.amount < rule.amount_min:
        return False
    if rule.amount_max is not None and target.amount > rule.amount_max:
        return False
    if rule.merchant_regex or rule.merchant_exact:
        merchant = fold(target.merchant)
        if not merchant:
            return False
        if rule.merchant_exact and fold(rule.merchant_exact) != merchant:
            return False
        if rule.merchant_regex:
            compiled = _compile(rule.merchant_regex)
            if compiled is None or compiled.search(merchant) is None:
                return False
    return True


def first_category(rules: Sequence[RuleSpec], target: RuleTarget) -> RuleSpec | None:
    """The first ordered rule that matches and sets a category."""
    return next((r for r in rules if r.category_id is not None and matches(r, target)), None)


def first_flow_kind(rules: Sequence[RuleSpec], target: RuleTarget) -> RuleSpec | None:
    """The first ordered rule that matches and sets a flow kind."""
    return next((r for r in rules if r.flow_kind and matches(r, target)), None)
