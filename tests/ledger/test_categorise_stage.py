"""The categorise stage (spec S4.2, S4.3): rules, moved kinds, scoping, then the model step."""

import contextlib
import re
from collections.abc import Callable
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

import pytest
from django.db import connection, transaction
from django.db.models import F
from django.test.utils import CaptureQueriesContext

from connections.models import Account
from ledger.categoriser import Categoriser
from ledger.domain.categorise import CategoryAnswer, CategoryOption, CategoryQuery
from ledger.models import Category, RefundLink, Rule, Transaction
from ledger.pipeline import StageContext
from ledger.services.categorise import CATEGORISED_KINDS, categorise_window, load_rules
from ledger.stages import CategoriseStage, RefundsStage
from tests.factories import AccountFactory, CategoryFactory, RuleFactory, TransactionFactory
from tests.fakes.categoriser import FakeCategoriser
from tests.rowlocks import DEBITS_FIRST_LOCK, row_locks, rows_locked_by

pytestmark = pytest.mark.django_db

DAY = date(2026, 11, 10)
Make = Callable[..., Transaction]


def _account() -> Account:
    return AccountFactory.create()


def _txn(account: Account, amount: int = -500, **kw: Any) -> Transaction:
    fields: dict[str, Any] = {
        "booked_on": DAY,
        "merchant": "Corner Grocer",
        "flow_kind": "spend",
    }
    fields.update(kw)
    return TransactionFactory.create(account=account, amount=amount, **fields)


def _category(name: str = "Groceries") -> Category:
    return Category.objects.get_or_create(name=name)[0]


def _rule(category: Category | None = None, **kw: Any) -> Rule:
    fields: dict[str, Any] = {"match_merchant_regex": "grocer", "set_category": category}
    fields.update(kw)
    return RuleFactory.create(**fields)


def _fresh(row: Transaction) -> Transaction:
    return Transaction.objects.get(id=row.id)


def _run(categoriser: Categoriser | None = None, **kw: Any) -> Any:
    return categorise_window(StageContext(**kw), categoriser=categoriser)


_ZERO_MODEL_COUNTS = {
    "model_applied": 0,
    "model_review": 0,
    "model_failed": 0,
    "bad_answer": 0,
    "deferred": 0,
    "no_merchant_review": 0,
    "disabled_review": 0,
    "exhausted_review": 0,
}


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
        **_ZERO_MODEL_COUNTS,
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
    account = _account()
    row = _txn(account, category=mine, category_source="manual")
    # A purchase the rule categorises, and a manually categorised credit that refunds it.
    _txn(account, -900, booked_on=DAY - timedelta(days=3))
    credit = _txn(account, 400, flow_kind="income", category=mine, category_source="manual")
    Transaction.objects.filter(amount__in=(-900, 400)).update(
        amount_reporting=F("amount"), reporting_currency="GBP", fx_source="none"
    )
    _rule(cat)
    before = _fresh(row)
    for _ in range(2):
        _run()
        RefundsStage().run(StageContext())
    after = _fresh(row)
    assert after.category == mine
    assert after.category_source == "manual"
    assert after.category_rule is None
    assert after.updated_at == before.updated_at
    refunded = _fresh(credit)
    assert RefundLink.objects.filter(refund_txn=credit).exists()
    assert (refunded.flow_kind, refunded.category, refunded.category_source) == (
        "refund",
        mine,
        "manual",
    )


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


def test_unmatched_blank_row_left_alone_and_counted(settings: Any) -> None:
    # No calls this run, so the row is deferred: only the rules step could have touched it.
    settings.CATEGORISER_MAX_CALLS = 0
    row = _txn(_account())
    before = _fresh(row)
    result = _run(FakeCategoriser({}))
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


def test_stage_wrapper_and_kinds(settings: Any) -> None:
    settings.CATEGORISER_MODEL = ""  # the default factory must never reach the network here
    assert CategoriseStage().name == "categorise"
    assert CategoriseStage().run(StageContext()).ok
    assert CATEGORISED_KINDS == ("spend", "fee", "refund", "income", "interest")


# The model step (spec S4.3).


def _child(parent: str, name: str) -> Category:
    return Category.objects.get(parent__name=parent, name=name)


def test_confidence_at_threshold_applied(settings: Any) -> None:
    settings.CATEGORISER_MIN_CONFIDENCE = Decimal("0.8")
    cat = _child("Groceries", "Supermarket")
    row = _txn(_account(), merchant="Synthetic Mart")
    fake = FakeCategoriser({"Synthetic Mart": (cat.id, Decimal("0.800"))})
    result = _run(fake)
    got = _fresh(row)
    assert (got.category, got.category_source) == (cat, "model")
    assert got.category_confidence == Decimal("0.800")
    assert got.category_suggestion is None
    assert got.category_review is False
    assert got.category_rule is None
    assert result.ok
    assert result.counts["model_applied"] == 1
    assert result.counts["model_review"] == 0

    stamp = got.updated_at
    again = _run(fake)
    assert len(fake.calls) == 1, "a model-set row was sent again"
    assert again.counts["model_applied"] == 0
    assert _fresh(row).updated_at == stamp


def test_below_threshold_goes_to_review_with_suggestion(settings: Any) -> None:
    settings.CATEGORISER_MIN_CONFIDENCE = Decimal("0.8")
    cat = _child("Groceries", "Supermarket")
    row = _txn(_account(), merchant="Synthetic Mart")
    fake = FakeCategoriser({"Synthetic Mart": (cat.id, Decimal("0.799"))})
    result = _run(fake)
    got = _fresh(row)
    assert got.category is None
    assert got.category_source == ""
    assert got.category_suggestion == cat
    assert got.category_confidence == Decimal("0.799")
    assert got.category_review is True
    assert result.counts["model_review"] == 1
    assert result.counts["model_applied"] == 0

    stamp = got.updated_at
    _run(fake)
    assert len(fake.calls) == 1, "a row waiting for review was sent again"
    assert _fresh(row).updated_at == stamp


def test_failure_counts_attempts_then_reviews(caplog: pytest.LogCaptureFixture) -> None:
    row = _txn(_account(), merchant="Synthetic Mart")
    fake = FakeCategoriser({}, fail="http_500")
    for attempt in (1, 2, 3):
        result = _run(fake)
        got = _fresh(row)
        assert result.ok
        assert result.counts["model_failed"] == 1
        assert got.category_attempts == attempt
        assert got.category_review is (attempt == 3)
        assert got.category is None
        assert got.category_suggestion is None
        assert got.category_source == ""
    assert result.counts["exhausted_review"] == 1
    assert "categoriser call failed: http_500" in caplog.text
    assert "Synthetic Mart" not in caplog.text

    _run(fake)
    assert len(fake.calls) == 3, "a row in review after 3 failures was sent again"


def test_row_with_spent_attempts_goes_to_review_without_call() -> None:
    row = _txn(_account(), merchant="Synthetic Mart", category_attempts=3)
    fake = FakeCategoriser({})
    result = _run(fake)
    assert fake.calls == []
    assert _fresh(row).category_review is True
    assert result.counts["exhausted_review"] == 1


def test_only_categoriser_errors_are_caught() -> None:
    class Broken:
        def categorise(self, items: Any, options: Any) -> list[CategoryAnswer]:
            raise RuntimeError("bug")

    _txn(_account(), merchant="Synthetic Mart")
    with pytest.raises(RuntimeError):
        _run(Broken())


def test_disabled_categoriser_sends_unmatched_to_review() -> None:
    a = _account()
    loose = _txn(a, merchant="Synthetic Mart")
    no_name = _txn(a, merchant="", description="SYNTHETIC REF 1")
    result = _run(None)
    for row in (loose, no_name):
        got = _fresh(row)
        assert got.category_review is True
        assert got.category is None
        assert got.category_suggestion is None
        assert got.category_attempts == 0
    assert result.ok
    assert result.counts["disabled_review"] == 2


def test_disabled_categoriser_leaves_rule_matches_alone() -> None:
    cat = _category()
    a = _account()
    matched = _txn(a)
    loose = _txn(a, merchant="Synthetic Mart")
    _rule(cat)
    result = _run(None)
    assert (_fresh(matched).category, _fresh(matched).category_review) == (cat, False)
    assert _fresh(loose).category_review is True
    assert result.counts["disabled_review"] == 1
    stamps = {r.id: _fresh(r).updated_at for r in (matched, loose)}
    _run(None)
    assert {r.id: _fresh(r).updated_at for r in (matched, loose)} == stamps


def test_blank_merchant_goes_to_review_without_call() -> None:
    a = _account()
    blank = _txn(a, merchant="", description="SYNTHETIC REF 1")
    spaces = _txn(a, merchant="   ", description="SYNTHETIC REF 2")
    fake = FakeCategoriser({})
    result = _run(fake)
    assert fake.calls == []
    for row in (blank, spaces):
        got = _fresh(row)
        assert got.category_review is True
        assert got.category_suggestion is None
        assert got.category_attempts == 0
    assert result.counts["no_merchant_review"] == 2


def test_description_is_never_sent() -> None:
    _txn(_account(), merchant="Synthetic Mart", description="SYNTHETIC PERSON REF 42")
    fake = FakeCategoriser({})
    _run(fake)
    assert len(fake.calls) == 1
    assert "SYNTHETIC PERSON" not in repr(fake.calls)


def test_max_calls_defers_rest(settings: Any) -> None:
    settings.CATEGORISER_BATCH = 1
    settings.CATEGORISER_MAX_CALLS = 2
    a = _account()
    rows = [_txn(a, merchant=f"Synthetic Shop {n}") for n in range(3)]
    fake = FakeCategoriser({})
    result = _run(fake)
    assert len(fake.calls) == 2
    assert all(len(batch) == 1 for batch in fake.calls)
    assert result.counts["deferred"] == 1
    assert result.counts["bad_answer"] == 2
    # The two sent rows got no answer, which costs an attempt. The deferred one wasn't sent.
    assert sorted(_fresh(r).category_attempts for r in rows) == [0, 1, 1]
    assert not any(_fresh(r).category_review for r in rows)


def test_batches_hold_at_most_the_batch_size(settings: Any) -> None:
    settings.CATEGORISER_BATCH = 2
    a = _account()
    for n in range(5):
        _txn(a, merchant=f"Synthetic Shop {n}")
    fake = FakeCategoriser({})
    _run(fake)
    assert [len(batch) for batch in fake.calls] == [2, 2, 1]
    for batch in fake.calls:
        assert [q.ref for q in batch] == [f"q{i}" for i in range(len(batch))]


def test_identical_rows_share_one_query() -> None:
    cat = _child("Groceries", "Supermarket")
    a = _account()
    twins = [_txn(a, merchant=name) for name in ("Synthetic Mart", "  SYNTHETIC  mart ")]
    other_amount = _txn(a, -501, merchant="Synthetic Mart")
    # The shared query carries whichever spelling it saw first, so the fake knows both.
    answer = (cat.id, Decimal("0.900"))
    fake = FakeCategoriser({"Synthetic Mart": answer, "SYNTHETIC  mart": answer})
    result = _run(fake)
    assert len(fake.calls) == 1
    assert sorted(q.amount for q in fake.calls[0]) == [-501, -500]
    for row in [*twins, other_amount]:
        assert (_fresh(row).category, _fresh(row).category_source) == (cat, "model")
    assert result.counts["model_applied"] == 3


def test_options_follow_the_sign() -> None:
    a = _account()
    _txn(a, -500, merchant="Synthetic Out")
    _txn(a, 500, merchant="Synthetic In", flow_kind="income")
    seen: list[tuple[list[CategoryQuery], list[CategoryOption]]] = []

    class Recorder:
        def categorise(self, items: Any, options: Any) -> list[CategoryAnswer]:
            seen.append((list(items), list(options)))
            return []

    _run(Recorder())
    assert len(seen) == 2, "a batch mixed signs"
    by_sign = {items[0].amount < 0: (items, options) for items, options in seen}
    out_items, out_options = by_sign[True]
    in_items, in_options = by_sign[False]
    assert [q.merchant for q in out_items] == ["Synthetic Out"]
    assert [q.merchant for q in in_items] == ["Synthetic In"]
    children = Category.objects.filter(parent__isnull=False)
    spend = children.filter(is_spend=True)
    assert {o.id for o in out_options} == set(spend.values_list("id", flat=True))
    assert {o.id for o in in_options} == set(children.values_list("id", flat=True))
    supermarket = _child("Groceries", "Supermarket")
    salary = _child("Income", "Salary")
    labels = {o.id: o.label for o in in_options}
    assert labels[supermarket.id] == "Groceries / Supermarket"
    assert labels[salary.id] == "Income / Salary"
    assert salary.id not in {o.id for o in out_options}


def test_answer_for_one_ref_only_leaves_the_other_for_next_run() -> None:
    cat = _child("Groceries", "Supermarket")
    a = _account()
    known = _txn(a, merchant="Synthetic Mart")
    unknown = _txn(a, merchant="Synthetic Mystery")
    fake = FakeCategoriser({"Synthetic Mart": (cat.id, Decimal("0.950"))})
    result = _run(fake)
    assert _fresh(known).category == cat
    got = _fresh(unknown)
    assert (got.category_source, got.category_review, got.category_attempts) == ("", False, 1)
    assert result.counts["bad_answer"] == 1
    assert result.counts["model_failed"] == 0
    _run(fake)
    assert [q.merchant for q in fake.calls[1]] == ["Synthetic Mystery"]


def test_row_the_model_keeps_skipping_reaches_review_after_three_runs() -> None:
    cat = _child("Groceries", "Supermarket")
    a = _account()
    known = _txn(a, merchant="Synthetic Mart")
    skipped = _txn(a, merchant="Synthetic Mystery")
    fake = FakeCategoriser({"Synthetic Mart": (cat.id, Decimal("0.950"))})
    for attempt in (1, 2, 3):
        result = _run(fake)
        got = _fresh(skipped)
        assert result.ok
        assert result.counts["bad_answer"] == 1
        assert result.counts["model_failed"] == 0
        assert got.category_attempts == attempt
        assert got.category_review is (attempt == 3)
        assert got.category is None
        assert got.category_suggestion is None
        assert got.category_source == ""
    assert result.counts["exhausted_review"] == 1
    assert _fresh(known).category_attempts == 0

    _run(fake)
    assert len(fake.calls) == 3, "a row in review after 3 skipped answers was sent again"


def test_answer_outside_the_offer_is_dropped_and_retried() -> None:
    salary, supermarket = _child("Income", "Salary"), _child("Groceries", "Supermarket")
    a = _account()
    not_offered = _txn(a, merchant="Synthetic Out")  # money out: Salary isn't on offer
    unknown_id = _txn(a, merchant="Synthetic Odd")
    fake = FakeCategoriser(
        {
            "Synthetic Out": (salary.id, Decimal("0.990")),
            "Synthetic Odd": (supermarket.id + 100_000, Decimal("0.990")),
        }
    )
    result = _run(fake)
    for row in (not_offered, unknown_id):
        got = _fresh(row)
        assert got.category is None
        assert got.category_suggestion is None
        assert (got.category_source, got.category_review, got.category_attempts) == ("", False, 1)
    assert result.counts["bad_answer"] == 2
    assert result.counts["model_applied"] == 0
    _run(fake)
    assert len(fake.calls) == 2, "dropped answers were not retried next run"


def test_answer_for_a_ref_not_in_the_batch_is_dropped() -> None:
    cat = _child("Groceries", "Supermarket")
    row = _txn(_account(), merchant="Synthetic Mart")

    class StrayRefs:
        def categorise(self, items: Any, options: Any) -> list[CategoryAnswer]:
            return [
                CategoryAnswer("q99", cat.id, Decimal("0.990")),
                CategoryAnswer(items[0].ref, cat.id, Decimal("0.500")),
                CategoryAnswer(items[0].ref, cat.id, Decimal("0.990")),
            ]

    result = _run(StrayRefs())
    got = _fresh(row)
    assert (got.category, got.category_suggestion, got.category_review) == (None, cat, True)
    assert got.category_confidence == Decimal("0.500"), "the first answer for a ref wins"
    assert result.counts["model_review"] == 1
    assert result.counts["bad_answer"] == 0


def test_category_deleted_during_the_call_is_dropped() -> None:
    gone = CategoryFactory.create(name="Synthetic Gone", parent=_category("Synthetic Parent"))
    applied = _txn(_account(), merchant="Synthetic Mart")
    suggested = _txn(_account(), merchant="Synthetic Shop")

    class DeletesMidCall:
        def categorise(self, items: Any, options: Any) -> list[CategoryAnswer]:
            assert gone.id in {o.id for o in options}
            Category.objects.filter(id=gone.id).delete()
            confidence = {"Synthetic Mart": Decimal("0.990"), "Synthetic Shop": Decimal("0.100")}
            return [CategoryAnswer(q.ref, gone.id, confidence[q.merchant]) for q in items]

    result = _run(DeletesMidCall())
    for row in (applied, suggested):
        got = _fresh(row)
        assert got.category_id is None
        assert got.category_suggestion_id is None
        assert (got.category_source, got.category_review, got.category_attempts) == ("", False, 1)
    assert result.counts["bad_answer"] == 2
    assert result.counts["model_applied"] == 0
    assert result.counts["model_review"] == 0


def test_model_never_overrides_rule_or_manual() -> None:
    cat, mine, guess = _category(), _category("Gifts"), _child("Groceries", "Supermarket")
    a = _account()
    ruled = _txn(a, merchant="Corner Grocer")
    manual = _txn(a, merchant="Synthetic Mart", category=mine, category_source="manual")
    refund = _txn(
        a,
        500,
        merchant="Synthetic Mart",
        flow_kind="refund",
        category=mine,
        category_source="refund",
    )
    _rule(cat)
    fake = FakeCategoriser(
        {name: (guess.id, Decimal("0.990")) for name in ("Corner Grocer", "Synthetic Mart")}
    )
    result = _run(fake)
    assert fake.calls == []
    assert (_fresh(ruled).category, _fresh(ruled).category_source) == (cat, "rule")
    assert (_fresh(manual).category, _fresh(manual).category_source) == (mine, "manual")
    assert (_fresh(refund).category, _fresh(refund).category_source) == (mine, "refund")
    assert result.counts["model_applied"] == 0


def test_manual_edit_during_the_call_wins() -> None:
    mine, guess = _category("Gifts"), _child("Groceries", "Supermarket")
    row = _txn(_account(), merchant="Synthetic Mart")

    class EditsMidCall:
        def categorise(self, items: Any, options: Any) -> list[CategoryAnswer]:
            Transaction.objects.filter(id=row.id).update(category=mine, category_source="manual")
            return [CategoryAnswer(items[0].ref, guess.id, Decimal("0.990"))]

    result = _run(EditsMidCall())
    got = _fresh(row)
    assert (got.category, got.category_source) == (mine, "manual")
    assert result.counts["model_applied"] == 0


def test_stage_builds_one_categoriser_per_run_and_closes_it() -> None:
    cat = _child("Groceries", "Supermarket")
    row = _txn(_account(), merchant="Synthetic Mart")
    built: list[Any] = []

    class Closing(FakeCategoriser):
        closed = False

        def close(self) -> None:
            self.closed = True

    def factory() -> Categoriser:
        fake = Closing({"Synthetic Mart": (cat.id, Decimal("0.900"))})
        built.append(fake)
        return fake

    result = CategoriseStage(categoriser_factory=factory).run(StageContext())
    assert result.ok
    assert len(built) == 1
    assert built[0].closed
    assert _fresh(row).category_source == "model"


def test_stage_with_no_categoriser_reviews_unmatched() -> None:
    row = _txn(_account(), merchant="Synthetic Mart")
    result = CategoriseStage(categoriser_factory=lambda: None).run(StageContext())
    assert result.ok
    assert _fresh(row).category_review is True
    assert result.counts["disabled_review"] == 1


# --- lock order (#282) ----------------------------------------------------------------------


def test_the_stage_locks_its_rows_debits_first_in_one_statement_per_step() -> None:
    """A step that locks in more than one statement can take a debit after credits, and
    so deadlock against an edit that locks the same rows debits first (`ledger.locking`).

    The rules step locks the rows it applies rules to and the moved rows it clears together.
    Here a credit has the lowest id, and there is a row of each sort.
    """
    groceries = _category()
    _rule(groceries)
    a = _account()
    salary = _txn(a, 2500, flow_kind="income")
    spend = _txn(a)
    moved = _txn(a, -900, flow_kind="transfer", category=groceries, category_source="rule")
    unknown = _txn(a, merchant="Unknown Shop")
    assert salary.id < spend.id

    counts: dict[str, int] = {}
    # Rolled back, so the lock query can be run again on the rows it saw.
    with CaptureQueriesContext(connection) as ctx, contextlib.suppress(_Undo), transaction.atomic():
        counts = _run().counts
        raise _Undo

    assert (counts["rule_applied"], counts["moved_cleared"]) == (2, 1)
    assert counts["disabled_review"] == 1
    rows = row_locks(ctx.captured_queries)
    # the rules step, then the inbox for the row no rule matched
    assert len(rows) == 2, rows
    for sql in rows:
        assert re.search(DEBITS_FIRST_LOCK, sql), sql
    # One statement took both sorts: the rows to apply rules to and the moved row.
    assert rows_locked_by(rows[0]) == {salary.id, spend.id, moved.id, unknown.id}
    assert rows_locked_by(rows[1]) == {unknown.id}


class _Undo(Exception):
    pass
