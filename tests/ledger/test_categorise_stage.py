"""The categorise stage, rules part (spec S4.2): rule matches, clears, moved kinds, scoping."""

from collections.abc import Callable
from datetime import date
from decimal import Decimal
from itertools import count
from typing import Any

import pytest

from connections.models import Account, Connection, Institution
from ledger.models import Category, Rule, Transaction
from ledger.pipeline import StageContext
from ledger.services.categorise import CATEGORISED_KINDS, categorise_window, load_rules
from ledger.stages import CategoriseStage

pytestmark = pytest.mark.django_db

DAY = date(2026, 11, 10)
_seq = count()
Make = Callable[..., Transaction]


def _account() -> Account:
    n = next(_seq)
    inst = Institution.objects.create(
        name=f"Synthetic Bank {n}", country="GB", connector_type="banksync"
    )
    conn = Connection.objects.create(institution=inst, status="active")
    return Account.objects.create(
        connection=conn, external_id=f"acc_{n}", name="Synthetic", type="current", currency="GBP"
    )


def _txn(account: Account, amount: int = -500, **kw: Any) -> Transaction:
    fields: dict[str, Any] = {
        "account": account,
        "dedupe_hash": f"h-{next(_seq)}",
        "booked_on": DAY,
        "amount": amount,
        "currency": "GBP",
        "merchant": "Corner Grocer",
        "flow_kind": "spend",
    }
    fields.update(kw)
    return Transaction.objects.create(**fields)


def _category(name: str = "Groceries") -> Category:
    return Category.objects.get_or_create(name=name)[0]


def _rule(category: Category | None = None, **kw: Any) -> Rule:
    fields: dict[str, Any] = {"match_merchant_regex": "grocer", "set_category": category}
    fields.update(kw)
    return Rule.objects.create(**fields)


def _fresh(row: Transaction) -> Transaction:
    return Transaction.objects.get(id=row.id)


def _run(**kw: Any) -> Any:
    return categorise_window(StageContext(**kw))


def test_rule_sets_category_and_source() -> None:
    cat, row = _category(), _txn(_account(), category_review=True)
    rule = _rule(cat)
    result = _run()
    got = _fresh(row)
    assert got.category == cat
    assert got.category_source == "rule"
    assert got.category_rule == rule
    assert got.category_review is False
    assert result.name == "categorise"
    assert result.ok
    assert result.counts == {
        "rule_applied": 1,
        "rule_cleared": 0,
        "unmatched": 0,
        "moved_cleared": 0,
        "rule_invalid": 0,
    }


def test_rule_clears_suggestion_and_confidence() -> None:
    cat, other = _category(), _category("Eating out")
    row = _txn(
        _account(),
        category_source="model",
        category=other,
        category_suggestion=other,
        category_confidence=Decimal("0.400"),
        category_review=True,
    )
    _rule(cat)
    _run()
    got = _fresh(row)
    assert got.category == cat
    assert got.category_suggestion is None
    assert got.category_confidence is None


def test_manual_category_survives_rules_and_refunds() -> None:
    cat, mine = _category(), _category("Gifts")
    row = _txn(_account(), category=mine, category_source="manual")
    _rule(cat)
    before = _fresh(row)
    _run()
    _run()
    after = _fresh(row)
    assert after.category == mine
    assert after.category_source == "manual"
    assert after.category_rule is None
    assert after.updated_at == before.updated_at


def test_refund_source_row_untouched() -> None:
    cat, other = _category(), _category("Eating out")
    row = _txn(_account(), 500, flow_kind="refund", category=other, category_source="refund")
    _rule(cat)
    before = _fresh(row)
    _run()
    after = _fresh(row)
    assert (after.category, after.category_source) == (other, "refund")
    assert after.updated_at == before.updated_at


def test_model_category_overridden_by_new_rule() -> None:
    cat, guess = _category(), _category("Eating out")
    row = _txn(_account(), category=guess, category_source="model")
    rule = _rule(cat)
    _run()
    got = _fresh(row)
    assert (got.category, got.category_source, got.category_rule) == (cat, "rule", rule)


def test_model_category_kept_when_no_rule_matches() -> None:
    guess = _category("Eating out")
    row = _txn(_account(), category=guess, category_source="model")
    result = _run()
    got = _fresh(row)
    assert (got.category, got.category_source) == (guess, "model")
    assert result.counts["unmatched"] == 0
    assert result.counts["rule_cleared"] == 0


def test_deleted_rule_returns_row_to_unset() -> None:
    cat, row = _category(), _txn(_account())
    rule = _rule(cat)
    _run()
    rule.delete()
    result = _run()
    got = _fresh(row)
    assert got.category is None
    assert got.category_source == ""
    assert got.category_rule is None
    assert result.counts["rule_cleared"] == 1


def test_unmatched_blank_row_left_alone_and_counted() -> None:
    row = _txn(_account())
    before = _fresh(row)
    result = _run()
    assert result.counts["unmatched"] == 1
    assert _fresh(row).updated_at == before.updated_at


def test_moved_kinds_lose_non_manual_category() -> None:
    cat, mine = _category(), _category("Gifts")
    a = _account()
    ruled = _txn(
        a, flow_kind="transfer", category=cat, category_source="rule", category_review=True
    )
    kept = _txn(a, flow_kind="saving_investing", category=mine, category_source="manual")
    debt = _txn(a, flow_kind="debt_repayment", category_suggestion=cat, category_source="model")
    result = _run()
    got = _fresh(ruled)
    assert got.category is None
    assert got.category_source == ""
    assert got.category_rule is None
    assert got.category_review is False
    assert (_fresh(kept).category, _fresh(kept).category_source) == (mine, "manual")
    assert _fresh(debt).category_suggestion is None
    assert result.counts["moved_cleared"] == 2


def test_moved_kinds_clear_rule_link_and_confidence() -> None:
    cat = _category()
    rule = _rule(cat, match_merchant_regex="nothing matches")
    row = _txn(
        _account(),
        flow_kind="transfer",
        category_rule=rule,
        category_confidence=Decimal("0.900"),
    )
    _run()
    got = _fresh(row)
    assert got.category_rule is None
    assert got.category_confidence is None


def test_blank_kind_and_pending_rows_untouched() -> None:
    cat = _category()
    a = _account()
    blank = _txn(a, flow_kind="", category=cat, category_source="rule")
    pending = _txn(a, status="pending", category=cat, category_source="rule")
    pending_moved = _txn(a, status="pending", flow_kind="transfer", category=cat)
    _rule(cat, match_merchant_regex="nothing matches")
    result = _run()
    assert _fresh(blank).category == cat
    assert _fresh(pending).category == cat
    assert _fresh(pending_moved).category == cat
    assert result.counts["rule_cleared"] == 0
    assert result.counts["moved_cleared"] == 0


def test_window_and_connection_scoping() -> None:
    cat = _category()
    a, b = _account(), _account()
    inside = _txn(a)
    early = _txn(a, booked_on=date(2026, 11, 1))
    late = _txn(a, booked_on=date(2026, 11, 30))
    other = _txn(b)
    moved_out = _txn(a, booked_on=date(2026, 11, 1), flow_kind="transfer", category=cat)
    moved_other = _txn(b, flow_kind="transfer", category=cat)
    _rule(cat)
    _run(
        connection_ids=[a.connection_id],
        since=date(2026, 11, 5),
        until=date(2026, 11, 20),
    )
    assert _fresh(inside).category == cat
    for row in (early, late, other):
        assert _fresh(row).category_source == ""
    assert _fresh(moved_out).category == cat
    assert _fresh(moved_other).category == cat


def test_second_run_writes_nothing() -> None:
    cat = _category()
    a = _account()
    rows = [
        _txn(a),
        _txn(a, merchant="Mystery"),
        _txn(a, flow_kind="transfer", category=cat, category_source="rule"),
    ]
    _rule(cat)
    first = _run()
    stamps = {r.id: _fresh(r).updated_at for r in rows}
    second = _run()
    assert first.counts["rule_applied"] == 1
    assert first.counts["moved_cleared"] == 1
    assert second.counts["rule_applied"] == 0
    assert second.counts["moved_cleared"] == 0
    assert {r.id: _fresh(r).updated_at for r in rows} == stamps


def test_rule_that_sets_only_a_flow_kind_leaves_category_alone() -> None:
    cat = _category()
    row = _txn(_account(), category=cat, category_source="model")
    _rule(None, set_flow_kind="saving_investing")
    result = _run()
    got = _fresh(row)
    assert (got.category, got.category_source) == (cat, "model")
    assert result.counts["rule_applied"] == 0


def test_inactive_rule_does_not_match() -> None:
    cat, row = _category(), _txn(_account())
    _rule(cat, is_active=False)
    result = _run()
    assert _fresh(row).category_source == ""
    assert result.counts["unmatched"] == 1


def test_invalid_regex_is_counted_and_does_not_stop_the_stage() -> None:
    cat, row = _category(), _txn(_account())
    _rule(cat, match_merchant_regex="(unclosed", priority=10)
    good = _rule(cat, priority=1)
    result = _run()
    assert result.ok
    assert result.counts["rule_invalid"] == 1
    assert _fresh(row).category_rule == good


def test_load_rules_returns_active_rules_in_order() -> None:
    cat = _category()
    low = _rule(cat, priority=1)
    high = _rule(cat, priority=5)
    _rule(cat, is_active=False)
    learned = _rule(cat, source="learned", priority=99, match_merchant_exact="  Corner  GROCER ")
    specs = load_rules()
    assert [s.id for s in specs] == [high.id, low.id, learned.id]
    assert specs[2].merchant_exact == "corner grocer"
    assert specs[0].category_id == cat.id


def test_merchant_falls_back_to_description() -> None:
    cat = _category()
    row = _txn(_account(), merchant="", description="CORNER GROCER 123")
    _rule(cat)
    _run()
    assert _fresh(row).category == cat


def test_stage_wrapper_and_kinds() -> None:
    assert CategoriseStage().name == "categorise"
    assert CategoriseStage().run(StageContext()).ok
    assert CATEGORISED_KINDS == ("spend", "fee", "refund", "income", "interest")
