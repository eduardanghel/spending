"""Resolving review items on transactions, and the rules Eddie's choices teach (spec S4.4)."""

import re
import sys
from datetime import date
from decimal import Decimal
from typing import Any
from unittest.mock import patch

import pytest
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import IntegrityError, connection, transaction
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from connections.models import Account
from insights.selectors import totals_between
from ledger.models import Category, RefundLink, Rule, Transaction, TransferPair
from ledger.pipeline import StageContext
from ledger.services import legs, review
from ledger.services.categorise import categorise_window
from ledger.services.flow import classify_window, reclassify
from ledger.services.refunds import auto_refunds_of, link_window
from ledger.services.review import (
    ReviewStale,
    edit_transaction,
    pair_with,
    set_category,
    set_kind,
)
from spending.errors import SafeError
from tests.factories import (
    AccountFactory,
    RefundLinkFactory,
    RuleFactory,
    TransactionFactory,
    TransferPairFactory,
    UserFactory,
)
from tests.rowlocks import DEBITS_FIRST_LOCK, rows_locked_by

pytestmark = pytest.mark.django_db


def _account() -> Account:
    return AccountFactory.create()


@pytest.fixture
def acc() -> Account:
    return _account()


def _txn(account: Account, amount: int = -500, **kw: Any) -> Transaction:
    fields: dict[str, Any] = {
        "booked_on": "2026-11-10",
        "merchant": "Corner Grocer",
        "flow_kind": "spend",
    }
    fields.update(kw)
    return TransactionFactory.create(account=account, amount=amount, **fields)


def _waiting(account: Account, **kw: Any) -> Transaction:
    """A row in the inbox for a category, carrying the model's doubtful guess."""
    guess = _cat("Guess")
    fields: dict[str, Any] = {
        "category_review": True,
        "category_suggestion": guess,
        "category_confidence": Decimal("0.400"),
    }
    fields.update(kw)
    return _txn(account, **fields)


def _cat(name: str) -> Category:
    return Category.objects.get_or_create(name=name)[0]


def _fresh(row: Transaction) -> Transaction:
    return Transaction.objects.get(id=row.id)


def _learned() -> list[Rule]:
    return list(Rule.objects.filter(source="learned"))


# --- set_category ---------------------------------------------------------------------------


def test_set_category_creates_learned_rule_exact_merchant(acc: Account) -> None:
    groceries = _cat("Groceries")
    row = _waiting(acc, merchant="  Corner   GROCER ", description="Card payment ref 991")

    assert set_category(row.id, groceries.id) == 1

    got = _fresh(row)
    assert got.category_id == groceries.id
    assert got.category_source == "manual"
    assert got.category_rule_id is None
    assert got.category_suggestion_id is None
    assert got.category_confidence is None
    assert got.category_review is False

    [rule] = Rule.objects.all()
    assert rule.source == "learned"
    assert rule.match_merchant_exact == "corner grocer"
    assert rule.match_merchant_regex == ""
    assert rule.match_account_id is None
    assert rule.match_amount_min is None and rule.match_amount_max is None
    assert rule.set_category_id == groceries.id
    assert rule.set_flow_kind == ""
    assert rule.priority == 0
    assert rule.confirmations == 1
    assert rule.pending_category_id is None
    assert rule.is_active is True


def test_set_category_strengthens_existing_learned_rule(acc: Account) -> None:
    groceries = _cat("Groceries")
    set_category(_waiting(acc, merchant="Corner Grocer").id, groceries.id)
    set_category(_waiting(acc, merchant="CORNER grocer").id, groceries.id)

    [rule] = _learned()
    assert rule.confirmations == 2
    assert rule.set_category_id == groceries.id


def test_set_category_pending_then_switch(acc: Account) -> None:
    groceries, dining = _cat("Groceries"), _cat("Dining")
    for _ in range(3):
        set_category(_waiting(acc).id, groceries.id)

    set_category(_waiting(acc).id, dining.id)
    [rule] = _learned()
    assert (rule.set_category_id, rule.confirmations, rule.pending_category_id) == (
        groceries.id,
        3,
        dining.id,
    )

    set_category(_waiting(acc).id, dining.id)
    [rule] = _learned()
    assert (rule.set_category_id, rule.confirmations, rule.pending_category_id) == (
        dining.id,
        1,
        None,
    )


def test_set_category_interrupted_switch_keeps_rule(acc: Account) -> None:
    groceries, dining = _cat("Groceries"), _cat("Dining")
    set_category(_waiting(acc).id, groceries.id)
    set_category(_waiting(acc).id, dining.id)
    set_category(_waiting(acc).id, groceries.id)

    [rule] = _learned()
    assert (rule.set_category_id, rule.confirmations, rule.pending_category_id) == (
        groceries.id,
        2,
        None,
    )


def test_set_category_never_edits_manual_rule(acc: Account) -> None:
    groceries, dining = _cat("Groceries"), _cat("Dining")
    manual = RuleFactory.create(
        match_merchant_exact="corner grocer", set_category=groceries, priority=5
    )
    before = Rule.objects.filter(id=manual.id).values().get()

    set_category(_waiting(acc).id, dining.id)
    set_category(_waiting(acc).id, dining.id)

    assert Rule.objects.filter(id=manual.id).values().get() == before
    [learned] = _learned()
    assert learned.id != manual.id
    assert learned.set_category_id == dining.id
    assert learned.confirmations == 2


def test_set_category_does_not_reactivate_disabled_learned_rule(acc: Account) -> None:
    groceries = _cat("Groceries")
    rule = RuleFactory.create(
        source="learned",
        match_merchant_exact="corner grocer",
        set_category=groceries,
        confirmations=4,
        is_active=False,
    )
    set_category(_waiting(acc).id, groceries.id)
    rule.refresh_from_db()
    assert rule.is_active is False
    assert rule.confirmations == 5


def test_apply_to_similar_reactivates_disabled_learned_rule(acc: Account) -> None:
    # The stage loads only active rules. If the rule stayed off, the next categorise run
    # would clear every row it was just applied to, silently undoing Eddie's bulk choice.
    groceries = _cat("Groceries")
    rule = RuleFactory.create(
        source="learned",
        match_merchant_exact="corner grocer",
        set_category=groceries,
        confirmations=4,
        is_active=False,
    )
    similar = _txn(acc, category=_cat("Other"), category_source="model")

    assert set_category(_waiting(acc).id, groceries.id, apply_to_similar=True) == 2
    rule.refresh_from_db()
    assert rule.is_active is True

    categorise_window(StageContext(), categoriser=None)
    got = _fresh(similar)
    assert (got.category_id, got.category_source, got.category_rule_id) == (
        groceries.id,
        "rule",
        rule.id,
    )
    assert got.category_review is False


def test_blank_merchant_teaches_nothing(acc: Account) -> None:
    groceries = _cat("Groceries")
    row = _waiting(acc, merchant="", description="Corner Grocer")
    other = _txn(acc, merchant="", description="Corner Grocer")
    spaces = _waiting(acc, merchant="   ")

    assert set_category(row.id, groceries.id, apply_to_similar=True) == 1
    assert set_category(spaces.id, groceries.id, apply_to_similar=True) == 1

    assert not Rule.objects.exists()
    assert _fresh(row).category_source == "manual"
    assert _fresh(spaces).category_source == "manual"
    untouched = _fresh(other)
    assert untouched.category_id is None and untouched.category_source == ""


def test_learning_ignores_description(acc: Account) -> None:
    groceries = _cat("Groceries")
    set_category(
        _waiting(acc, merchant="Corner Grocer", description="Other Thing").id, groceries.id
    )
    [rule] = _learned()
    assert rule.match_merchant_exact == "corner grocer"


def test_apply_to_similar_skips_manual_rows(acc: Account) -> None:
    groceries, other_cat, guess = _cat("Groceries"), _cat("Other"), _cat("Guess")
    old_rule = RuleFactory.create(match_merchant_regex="nothing-like-it", set_category=other_cat)
    row = _waiting(acc)
    by_rule = _txn(
        acc,
        merchant="corner  grocer",
        category=other_cat,
        category_source="rule",
        category_rule=old_rule,
    )
    by_model = _txn(acc, merchant="CORNER GROCER", category=other_cat, category_source="model")
    waiting = _waiting(acc, merchant="Corner Grocer ", category_suggestion=guess)
    income = _txn(acc, amount=900, merchant="Corner Grocer", flow_kind="income")
    manual = _txn(acc, merchant="Corner Grocer", category=other_cat, category_source="manual")
    refund = _txn(
        acc,
        amount=500,
        merchant="Corner Grocer",
        flow_kind="refund",
        category=other_cat,
        category_source="refund",
    )
    moved = _txn(acc, merchant="Corner Grocer", flow_kind="transfer")
    pending = _txn(acc, merchant="Corner Grocer", status="pending")
    elsewhere = _txn(acc, merchant="Corner Grocer Two")

    assert set_category(row.id, groceries.id, apply_to_similar=True) == 5

    [rule] = _learned()
    for similar in (by_rule, by_model, waiting, income):
        got = _fresh(similar)
        assert got.category_id == groceries.id
        assert got.category_source == "rule"
        assert got.category_rule_id == rule.id
        assert got.category_suggestion_id is None
        assert got.category_confidence is None
        assert got.category_review is False
    assert _fresh(row).category_source == "manual"

    for kept in (manual, refund):
        got = _fresh(kept)
        assert (got.category_id, got.category_source) == (other_cat.id, kept.category_source)
    for kept in (moved, pending, elsewhere):
        got = _fresh(kept)
        assert (got.category_id, got.category_source) == (None, "")


def test_apply_to_similar_switches_the_rule_at_once(acc: Account) -> None:
    # "Apply to similar" says every row like this is Dining, which is as strong as a second
    # choice in a row. The rule switches now, so the stage won't flip the rows back.
    groceries, dining = _cat("Groceries"), _cat("Dining")
    for _ in range(2):
        set_category(_waiting(acc).id, groceries.id)
    similar = _txn(acc, category=groceries, category_source="model")
    row = _waiting(acc)

    assert set_category(row.id, dining.id, apply_to_similar=True) == 2

    [rule] = _learned()
    assert (rule.set_category_id, rule.confirmations, rule.pending_category_id) == (
        dining.id,
        1,
        None,
    )
    assert _fresh(row).category_id == dining.id
    got = _fresh(similar)
    assert (got.category_id, got.category_source, got.category_rule_id) == (
        dining.id,
        "rule",
        rule.id,
    )


def test_apply_to_similar_off_changes_only_the_row(acc: Account) -> None:
    groceries = _cat("Groceries")
    similar = _txn(acc, category_source="")
    assert set_category(_waiting(acc).id, groceries.id) == 1
    assert _fresh(similar).category_id is None


def test_set_category_unknown_category_is_validation_error(acc: Account) -> None:
    row = _waiting(acc)
    with pytest.raises(ValidationError):
        set_category(row.id, 999_999)
    assert _fresh(row).category_review is True
    assert not Rule.objects.exists()


def test_resolving_twice_raises_stale(acc: Account) -> None:
    groceries = _cat("Groceries")
    row = _waiting(acc)
    set_category(row.id, groceries.id)
    assert _fresh(row).category_source == "manual"

    with pytest.raises(ReviewStale) as exc:
        set_category(row.id, groceries.id)
    assert isinstance(exc.value, SafeError)
    assert str(row.id) in str(exc.value)
    [rule] = _learned()
    assert rule.confirmations == 1


def test_set_category_missing_row_is_stale() -> None:
    with pytest.raises(ReviewStale):
        set_category(424_242, _cat("Groceries").id)


def test_set_category_without_pending_edits_any_row(acc: Account) -> None:
    groceries = _cat("Groceries")
    row = _txn(acc, category_source="manual", category=_cat("Other"))
    assert set_category(row.id, groceries.id, require_pending=False) == 1
    assert _fresh(row).category_id == groceries.id


# --- pair_with ------------------------------------------------------------------------------


def test_pair_with_creates_manual_pair_and_clears_reasons(acc: Account) -> None:
    other_acc = _account()
    out = _txn(acc, -2500, review_reason="transfer_unmatched", needs_review=True)
    into = _txn(other_acc, 2500, review_reason="transfer_ambiguous", needs_review=True)

    # Called from the incoming leg: which side is which comes from the sign.
    pair_with(into.id, out.id)

    [pair] = TransferPair.objects.all()
    assert (pair.out_txn_id, pair.in_txn_id) == (out.id, into.id)
    assert pair.method == "manual"
    assert pair.confidence == Decimal("1")
    for leg in (out, into):
        got = _fresh(leg)
        assert got.review_reason == ""
        assert got.needs_review is False


def test_pair_with_refuses_invalid_pair(acc: Account) -> None:
    out = _txn(acc, -2500, review_reason="transfer_unmatched", needs_review=True)
    into = _txn(acc, 2500, review_reason="transfer_unmatched", needs_review=True)

    with pytest.raises(ValidationError):
        pair_with(out.id, into.id)

    assert not TransferPair.objects.exists()
    assert _fresh(out).review_reason == "transfer_unmatched"
    assert _fresh(into).needs_review is True


def test_pair_with_refuses_same_sign(acc: Account) -> None:
    a = _txn(acc, -2500, review_reason="transfer_unmatched", needs_review=True)
    b = _txn(_account(), -2500)
    with pytest.raises(ValidationError):
        pair_with(a.id, b.id)
    assert not TransferPair.objects.exists()


def test_pair_with_refuses_itself(acc: Account) -> None:
    a = _txn(acc, -2500, review_reason="transfer_unmatched", needs_review=True)
    with pytest.raises(ValidationError):
        pair_with(a.id, a.id)


def test_pair_with_refuses_leg_already_paired(acc: Account) -> None:
    other_acc = _account()
    out = _txn(acc, -2500, review_reason="transfer_ambiguous", needs_review=True)
    taken = _txn(other_acc, 2500)
    spare_out = _txn(acc, -2500)
    TransferPairFactory.create(
        out_txn=spare_out, in_txn=taken, method="auto", confidence=Decimal("0.9")
    )

    with pytest.raises(ValidationError):
        pair_with(out.id, taken.id)
    assert TransferPair.objects.count() == 1
    assert _fresh(out).review_reason == "transfer_ambiguous"


def test_pair_with_requires_pending(acc: Account) -> None:
    out = _txn(acc, -2500)
    into = _txn(_account(), 2500)
    with pytest.raises(ReviewStale):
        pair_with(out.id, into.id)
    with pytest.raises(ReviewStale):
        pair_with(out.id, 424_242)
    assert not TransferPair.objects.exists()

    pair_with(out.id, into.id, require_pending=False)
    assert TransferPair.objects.filter(method="manual").count() == 1


def test_pair_with_unlocks_both_legs_so_both_become_transfers(acc: Account) -> None:
    # Eddie's newest decision wins: pairing overrides an earlier "not a transfer" lock, so
    # neither leg is left counted as spend.
    other_acc = _account()
    out = _txn(acc, -2500, review_reason="transfer_unmatched", needs_review=True)
    into = _txn(other_acc, 2500, flow_kind="spend", flow_kind_locked=True)

    pair_with(out.id, into.id)

    for leg in (out, into):
        assert _fresh(leg).flow_kind_locked is False
    classify_window(StageContext())
    for leg in (out, into):
        got = _fresh(leg)
        assert got.flow_kind == "transfer"


def _converted(account: Account, amount: int, **kw: Any) -> Transaction:
    """A GBP row the FX stage has converted, so totals count it."""
    return _txn(account, amount, amount_reporting=amount, reporting_currency="GBP", **kw)


def test_pair_with_gives_both_legs_their_kinds_without_a_stage_run(acc: Account) -> None:
    # Both legs start as spend and income, as an unmatched transfer does, so the month's
    # spend counts the outgoing leg until the pair gives it its transfer kind.
    out = _converted(
        acc, -2500, flow_kind="spend", review_reason="transfer_unmatched", needs_review=True
    )
    into = _converted(_account(), 2500, flow_kind="income")
    month = (date(2026, 11, 1), date(2026, 11, 30))
    assert totals_between(*month).spend == 2500

    pair_with(out.id, into.id)

    assert {_fresh(leg).flow_kind for leg in (out, into)} == {"transfer"}
    assert totals_between(*month).spend == 0


@pytest.mark.parametrize(
    ("into_type", "kind"),
    [("card", "debt_repayment"), ("savings", "saving_investing"), ("current", "transfer")],
)
def test_pair_with_sets_the_kind_the_stage_would_and_the_stage_then_changes_nothing(
    acc: Account, into_type: str, kind: str
) -> None:
    into_acc = _account()
    into_acc.type = into_type
    into_acc.save(update_fields=["type"])
    out = _txn(acc, -2500, flow_kind="spend", review_reason="transfer_unmatched", needs_review=True)
    into = _txn(into_acc, 2500, flow_kind="spend", flow_kind_locked=True)

    pair_with(out.id, into.id)

    legs = [_fresh(out), _fresh(into)]
    assert [leg.flow_kind for leg in legs] == [kind, kind]
    before = [(r.flow_kind, r.review_reason, r.needs_review, r.updated_at) for r in legs]

    result = classify_window(StageContext())

    assert result.counts["changed"] == 0
    after = [_fresh(out), _fresh(into)]
    assert [(r.flow_kind, r.review_reason, r.needs_review, r.updated_at) for r in after] == before


def test_pair_with_sets_the_kinds_inside_its_own_transaction(acc: Account) -> None:
    # The kinds are written, then something fails. Only if the kinds share the pair's
    # transaction do the pair and the kinds roll back together.
    out = _txn(acc, -2500, flow_kind="spend", review_reason="transfer_unmatched", needs_review=True)
    into = _txn(_account(), 2500, flow_kind="income")
    written: list[set[str]] = []

    def then_fail(ids: list[int]) -> None:
        reclassify(ids)
        written.append({_fresh(out).flow_kind, _fresh(into).flow_kind})
        raise RuntimeError("boom")

    with patch.object(review, "reclassify", then_fail), pytest.raises(RuntimeError):
        pair_with(out.id, into.id)

    assert written == [{"transfer"}]
    assert not TransferPair.objects.exists()
    assert (_fresh(out).flow_kind, _fresh(into).flow_kind) == ("spend", "income")


def test_pair_with_refuses_unbooked_leg(acc: Account) -> None:
    out = _txn(acc, -2500, review_reason="transfer_unmatched", needs_review=True)
    pending = _txn(_account(), 2500, status="pending", flow_kind_locked=True)

    for a, b in ((out.id, pending.id), (pending.id, out.id)):
        with pytest.raises(ValidationError):
            pair_with(a, b, require_pending=False)

    assert not TransferPair.objects.exists()
    assert _fresh(out).review_reason == "transfer_unmatched"
    assert _fresh(out).needs_review is True
    assert _fresh(pending).flow_kind_locked is True


# --- set_kind -------------------------------------------------------------------------------


def test_set_kind_locks(acc: Account) -> None:
    row = _txn(acc, -2500, flow_kind="", review_reason="transfer_unmatched", needs_review=True)

    set_kind(row.id, "spend")

    got = _fresh(row)
    assert got.flow_kind == "spend"
    assert got.flow_kind_locked is True
    assert got.review_reason == ""
    assert got.needs_review is False

    with pytest.raises(ReviewStale):
        set_kind(row.id, "spend")


@pytest.mark.parametrize("kind", ["transfer", "not_a_kind", ""])
def test_set_kind_refuses_transfer_and_unknown(acc: Account, kind: str) -> None:
    row = _txn(acc, -2500, flow_kind="", review_reason="transfer_unmatched", needs_review=True)
    with pytest.raises(ValidationError):
        set_kind(row.id, kind)
    got = _fresh(row)
    assert (got.flow_kind, got.flow_kind_locked, got.review_reason) == (
        "",
        False,
        "transfer_unmatched",
    )


def test_set_kind_missing_row_is_stale() -> None:
    with pytest.raises(ReviewStale):
        set_kind(424_242, "spend")


# --- the learned-rule constraint --------------------------------------------------------------


def test_one_learned_rule_per_merchant() -> None:
    groceries = _cat("Groceries")
    RuleFactory.create(
        source="learned", match_merchant_exact="corner grocer", set_category=groceries
    )
    # Manual rules may share the merchant.
    RuleFactory.create(match_merchant_exact="corner grocer", set_category=groceries)
    with pytest.raises(IntegrityError), transaction.atomic():
        RuleFactory.create(
            source="learned", match_merchant_exact="corner grocer", set_category=groceries
        )


# --- apply to similar defers to manual rules ------------------------------------------------


def test_apply_to_similar_leaves_rows_a_manual_rule_categorises(acc: Account) -> None:
    # A manual rule beats the learned rule in the stage. Pointing its rows at the learned
    # rule would only have the next categorise run move them back, rewriting each row.
    groceries, coffee = _cat("Groceries"), _cat("Coffee")
    manual = RuleFactory.create(match_merchant_regex=r"^corner", set_category=coffee)
    by_manual = _txn(acc, category=coffee, category_source="rule", category_rule=manual)
    # Not categorised yet, but the manual rule would claim it on the next run.
    by_model = _txn(acc, category=groceries, category_source="model")
    row = _waiting(acc)

    assert set_category(row.id, groceries.id, apply_to_similar=True) == 1

    got = _fresh(by_manual)
    assert (got.category_id, got.category_source, got.category_rule_id) == (
        coffee.id,
        "rule",
        manual.id,
    )
    assert _fresh(by_model).category_source == "model"

    categorise_window(StageContext(), categoriser=None)
    stamp = _fresh(by_manual).updated_at
    categorise_window(StageContext(), categoriser=None)
    got = _fresh(by_manual)
    assert (got.category_rule_id, got.updated_at) == (manual.id, stamp)
    assert _fresh(by_model).category_rule_id == manual.id


def test_apply_to_similar_then_a_sync_changes_nothing(acc: Account) -> None:
    # A manual rule that doesn't match these rows (wrong account) must not hold them back.
    groceries, coffee = _cat("Groceries"), _cat("Coffee")
    RuleFactory.create(
        match_merchant_regex=r"^corner", match_account=_account(), set_category=coffee
    )
    similar = _txn(acc, category=coffee, category_source="model")
    row = _waiting(acc)

    assert set_category(row.id, groceries.id, apply_to_similar=True) == 2
    stamp = _fresh(similar).updated_at

    categorise_window(StageContext(), categoriser=None)
    got = _fresh(similar)
    [rule] = _learned()
    assert (got.category_id, got.category_rule_id, got.updated_at) == (
        groceries.id,
        rule.id,
        stamp,
    )


# --- learned rules are stored folded --------------------------------------------------------


def test_learned_rule_saved_unfolded_is_stored_folded_and_reused(acc: Account) -> None:
    # The admin saves a rule through full_clean() then save(), as here.
    groceries = _cat("Groceries")
    rule = Rule(source="learned", match_merchant_exact="  Corner   GROCER ", set_category=groceries)
    rule.full_clean()
    rule.save()
    rule.refresh_from_db()
    assert rule.match_merchant_exact == "corner grocer"

    row = _txn(acc)
    categorise_window(StageContext(), categoriser=None)
    assert _fresh(row).category_rule_id == rule.id

    set_category(_waiting(acc).id, groceries.id)
    assert [r.id for r in _learned()] == [rule.id]


def test_learned_rule_fold_reports_a_clash_as_a_form_error() -> None:
    groceries = _cat("Groceries")
    RuleFactory.create(
        source="learned", match_merchant_exact="corner grocer", set_category=groceries
    )
    clash = Rule(source="learned", match_merchant_exact="Corner Grocer", set_category=groceries)
    with pytest.raises(ValidationError):
        clash.full_clean()


@pytest.mark.parametrize("merchant", ["", "   ", "\u00a0\u2003", " \t\n"])
def test_learned_rule_whose_merchant_folds_to_nothing_is_refused(merchant: str) -> None:
    """An empty merchant means "any merchant", so a learned rule would match far too much.

    The amount range keeps `rule_matches_something` satisfied, so only `clean` stops it.
    """
    groceries = _cat("Groceries")
    rule = Rule(
        source="learned",
        match_merchant_exact=merchant,
        match_amount_min=-500,
        set_category=groceries,
    )
    with pytest.raises(ValidationError) as caught:
        rule.full_clean()
    assert "match_merchant_exact" in caught.value.message_dict


def test_manual_rule_with_no_merchant_is_still_allowed() -> None:
    groceries = _cat("Groceries")
    rule = Rule(match_merchant_exact="  ", match_amount_min=-500, set_category=groceries)
    rule.full_clean()


def test_admin_add_form_refuses_a_learned_rule_with_no_merchant(client: Client) -> None:
    groceries = _cat("Groceries")
    user = get_user_model().objects.create_superuser("staff", "staff@example.com", "pw")
    client.force_login(user)
    form = {
        "match_merchant_regex": "",
        "match_merchant_exact": "\u2003",
        "match_amount_min": "-500",
        "match_amount_max": "",
        "set_category": str(groceries.id),
        "set_flow_kind": "",
        "priority": "0",
        "source": "learned",
        "is_active": "on",
    }

    got = client.post(reverse("admin:ledger_rule_add"), form)

    assert got.status_code == 200  # the form comes back with the error
    assert "match_merchant_exact" in got.context["adminform"].form.errors
    assert not Rule.objects.exists()


def test_manual_rule_merchant_is_kept_as_typed() -> None:
    groceries = _cat("Groceries")
    rule = RuleFactory.create(match_merchant_exact="Corner  Grocer", set_category=groceries)
    rule.refresh_from_db()
    assert rule.match_merchant_exact == "Corner  Grocer"


def test_admin_add_form_stores_a_learned_rule_folded(client: Client) -> None:
    groceries = _cat("Groceries")
    RuleFactory.create(
        source="learned", match_merchant_exact="corner grocer", set_category=groceries
    )
    user = UserFactory.create(is_staff=True, is_superuser=True)
    client.force_login(user)
    form = {
        "match_merchant_regex": "",
        "match_amount_min": "",
        "match_amount_max": "",
        "set_category": str(groceries.id),
        "set_flow_kind": "",
        "priority": "0",
        "source": "learned",
        "is_active": "on",
    }

    added = client.post(
        reverse("admin:ledger_rule_add"), {**form, "match_merchant_exact": " Market  HALL "}
    )
    assert added.status_code == 302
    assert Rule.objects.filter(source="learned", match_merchant_exact="market hall").exists()

    clash = client.post(
        reverse("admin:ledger_rule_add"), {**form, "match_merchant_exact": "Corner  Grocer"}
    )
    assert clash.status_code == 200  # the form comes back with the error
    assert Rule.objects.filter(source="learned").count() == 2


# --- refunds follow their purchase (#245) ---------------------------------------------------


def _refund_of(purchase: Transaction, method: str, **kw: Any) -> Transaction:
    """A refund linked to the purchase, holding the copy the refunds stage gave it."""
    fields: dict[str, Any] = {
        "amount": 200,
        "flow_kind": "refund",
        "category_id": purchase.category_id,
        "category_source": "refund",
    }
    fields.update(kw)
    row = _txn(purchase.account, **fields)
    RefundLinkFactory.create(refund_txn=row, original_txn=purchase, method=method)
    return row


def test_recategorising_a_purchase_moves_its_refunds_at_once(acc: Account) -> None:
    groceries, dining, gifts = _cat("Groceries"), _cat("Dining"), _cat("Gifts")
    purchase = _txn(acc, category=groceries, category_source="rule")
    auto = _refund_of(purchase, "auto")
    hand = _refund_of(purchase, "manual", merchant="Something Else")
    mine = _refund_of(purchase, "manual", category_id=gifts.id, category_source="manual")
    other = _txn(acc, category=groceries, category_source="rule", merchant="Other Shop")
    unrelated = _refund_of(other, "auto")

    assert set_category(purchase.id, dining.id, require_pending=False) == 1

    for refund in (auto, hand):
        got = _fresh(refund)
        assert (got.category_id, got.category_source) == (dining.id, "refund")
        assert got.updated_at > refund.updated_at
    assert (_fresh(mine).category_id, _fresh(mine).category_source) == (gifts.id, "manual")
    assert _fresh(unrelated).category_id == groceries.id


def test_refund_of_an_uncategorised_purchase_follows_the_first_choice(acc: Account) -> None:
    """The model left the purchase in the inbox, and categorised its refund on its own.

    The refunds stage replaces any category but a manual one on a linked refund, so the
    edit does too: Eddie's choice for the purchase reaches the refund at once.
    """
    dining, other = _cat("Dining"), _cat("Other")
    purchase = _waiting(acc)
    by_model = _refund_of(purchase, "auto", category_id=other.id, category_source="model")
    uncategorised = _refund_of(purchase, "manual", category_id=None, category_source="")

    set_category(purchase.id, dining.id)

    for refund in (by_model, uncategorised):
        got = _fresh(refund)
        assert (got.category_id, got.category_source) == (dining.id, "refund")


def test_apply_to_similar_moves_the_similar_rows_refunds(acc: Account) -> None:
    groceries, dining = _cat("Groceries"), _cat("Dining")
    row = _waiting(acc)
    similar = _txn(acc, category=groceries, category_source="model")
    refund = _refund_of(similar, "auto", merchant="Corner Grocer Returns")

    assert set_category(row.id, dining.id, apply_to_similar=True) == 2

    assert _fresh(similar).category_id == dining.id
    got = _fresh(refund)
    assert (got.category_id, got.category_source) == (dining.id, "refund")


def test_admin_edit_of_a_purchase_category_moves_its_refunds(acc: Account) -> None:
    groceries, dining = _cat("Groceries"), _cat("Dining")
    purchase = _txn(acc, category=groceries, category_source="rule")
    refund = _refund_of(purchase, "manual")

    edit_transaction(purchase.id, {"category_id": dining.id})
    got = _fresh(refund)
    assert (got.category_id, got.category_source) == (dining.id, "refund")

    # Clearing the purchase's category leaves the refund to the categoriser, as the stage does.
    edit_transaction(purchase.id, {"category_id": None})
    got = _fresh(refund)
    assert (got.category_id, got.category_source) == (None, "")


@pytest.mark.parametrize("method", ["auto", "manual"])
def test_admin_category_on_a_linked_refund_survives_the_refunds_stage(
    acc: Account, method: str
) -> None:
    """Eddie's category on a refund is his word, so the next run must not copy over it."""
    groceries, gifts = _cat("Groceries"), _cat("Gifts")
    converted: dict[str, Any] = {"amount_reporting": -500, "reporting_currency": "GBP"}
    purchase = _txn(acc, category=groceries, category_source="rule", **converted)
    refund = _refund_of(purchase, method, amount_reporting=200, reporting_currency="GBP")

    edit_transaction(refund.id, {"category_id": gifts.id})
    got = _fresh(refund)
    assert (got.category_id, got.category_source) == (gifts.id, "manual")

    link_window(StageContext())
    got = _fresh(refund)
    assert (got.category_id, got.category_source) == (gifts.id, "manual")
    assert RefundLink.objects.get(refund_txn=refund).original_txn_id == purchase.id


def test_admin_category_clears_what_the_stages_left(acc: Account) -> None:
    """A category chosen in the admin ends the row's inbox item, as one chosen in review does."""
    groceries = _cat("Groceries")
    rule = Rule.objects.create(match_merchant_regex="Grocer", set_category=groceries)
    row = _waiting(acc, category=groceries, category_source="rule", category_rule=rule)

    edit_transaction(row.id, {"category_id": groceries.id})

    got = _fresh(row)
    assert (got.category_id, got.category_source) == (groceries.id, "manual")
    assert (got.category_rule_id, got.category_suggestion_id) == (None, None)
    assert (got.category_confidence, got.category_review) == (None, False)


def test_admin_clearing_a_category_hands_the_row_back_to_the_stages(acc: Account) -> None:
    """A blank category is no choice to keep, so the next sync categorises the row again."""
    groceries = _cat("Groceries")
    Rule.objects.create(match_merchant_regex="Grocer", set_category=groceries)
    row = _txn(acc, category=groceries, category_source="manual")

    edit_transaction(row.id, {"category_id": None})
    got = _fresh(row)
    assert (got.category_id, got.category_source) == (None, "")

    categorise_window(StageContext(), categoriser=None)
    got = _fresh(row)
    assert (got.category_id, got.category_source) == (groceries.id, "rule")


def test_admin_edit_of_other_fields_leaves_the_refunds_alone(acc: Account) -> None:
    groceries = _cat("Groceries")
    purchase = _txn(acc, category=groceries, category_source="rule")
    refund = _refund_of(purchase, "auto")
    with CaptureQueriesContext(connection) as ctx:
        edit_transaction(purchase.id, {"description": "synthetic note"})
    assert not any("ledger_refundlink" in q["sql"] for q in ctx.captured_queries)
    assert _fresh(refund).updated_at == refund.updated_at


def test_refunds_are_locked_debits_first(acc: Account) -> None:
    groceries, dining = _cat("Groceries"), _cat("Dining")
    purchase = _txn(acc, category=groceries, category_source="rule")
    _refund_of(purchase, "auto")
    _refund_of(purchase, "manual", merchant="Something Else")
    with CaptureQueriesContext(connection) as ctx:
        set_category(purchase.id, dining.id, require_pending=False)
    refund_locks = [
        q["sql"]
        for q in ctx.captured_queries
        if "FOR UPDATE" in q["sql"] and "ledger_refundlink" in q["sql"]
    ]
    assert len(refund_locks) == 1, refund_locks
    assert re.search(DEBITS_FIRST_LOCK, refund_locks[0]), refund_locks[0]


# --- apply to similar locks only the same merchant (#245) -----------------------------------


def _similar_lock(queries: list[dict[str, str]]) -> str:
    """The one statement that locks the edited row with every row it may change."""
    locks = [q["sql"] for q in queries if "FOR UPDATE" in q["sql"]]
    sql = next(q for q in locks if 'FROM "ledger_transaction"' in q)
    assert re.search(DEBITS_FIRST_LOCK, sql), sql
    return sql


def test_apply_to_similar_locks_only_rows_with_the_same_merchant(acc: Account) -> None:
    other = _cat("Other")
    row = _waiting(acc)
    same = [
        _txn(acc, merchant=m, category=other, category_source="model")
        for m in ("CORNER GROCER", " corner\t grocer ", "Corner\x1cGrocer", "Corner\xa0Grocer")
    ]
    near = [
        _txn(acc, merchant=m, category=other, category_source="model")
        for m in ("Corner Grocer Two", "Cornergrocer", "Corner Grocers", "Café Grocer", "Other")
    ]

    with CaptureQueriesContext(connection) as ctx:
        assert set_category(row.id, _cat("Groceries").id, apply_to_similar=True) == 1 + len(same)

    assert rows_locked_by(_similar_lock(ctx.captured_queries)) == {row.id} | {r.id for r in same}
    for kept in near:
        assert _fresh(kept).category_id == other.id


def test_apply_to_similar_locks_the_similar_rows_refunds_in_the_same_statement(
    acc: Account,
) -> None:
    """The refunds of a similar row take its new category, so they are written too. Locked
    in a second statement, a refund (a credit) could be taken after a debit another writer
    then needs, which is the deadlock `ledger.locking` rules out."""
    other, groceries = _cat("Other"), _cat("Groceries")
    row = _waiting(acc)
    similar = _txn(acc, category=other, category_source="model")
    auto = _refund_of(similar, "auto", merchant="Synthetic Returns")
    hand = _refund_of(similar, "manual", merchant="Synthetic Returns")
    unrelated = _refund_of(_txn(acc, merchant="Other Shop"), "auto", merchant="Synthetic Returns")

    with CaptureQueriesContext(connection) as ctx:
        assert set_category(row.id, groceries.id, apply_to_similar=True) == 2

    locked = rows_locked_by(_similar_lock(ctx.captured_queries))
    assert locked == {row.id, similar.id, auto.id, hand.id}
    assert unrelated.id not in locked
    for refund in (auto, hand):
        assert (_fresh(refund).category_id, _fresh(refund).category_source) == (
            groceries.id,
            "refund",
        )


def test_apply_to_similar_still_finds_merchants_that_only_casefold_alike(acc: Account) -> None:
    """Postgres can't casefold, so rows that differ beyond ASCII case still need Python."""
    other, groceries = _cat("Other"), _cat("Groceries")
    row = _waiting(acc, merchant="Strasse Kiosk")
    same = [
        _txn(acc, merchant=m, category=other, category_source="model")
        for m in (
            "STRA\u00dfE KIOSK",
            "Stra\u1e9ee\u3000Kiosk",
            "Stra\u017f\u017fe Kiosk",
            "Strasse\u2028Kiosk",
        )
    ]
    near = _txn(acc, merchant="Straße Kiosk Zwei", category=other, category_source="model")

    assert set_category(row.id, groceries.id, apply_to_similar=True) == 1 + len(same)
    for moved in same:
        assert _fresh(moved).category_id == groceries.id
    assert _fresh(near).category_id == other.id


def test_apply_to_similar_with_a_merchant_beyond_ascii(acc: Account) -> None:
    other, groceries = _cat("Other"), _cat("Groceries")
    row = _waiting(acc, merchant="Café (Noir) & Co.*")
    same = _txn(acc, merchant="CAFÉ  (NOIR) & CO.*", category=other, category_source="model")
    near = [
        _txn(acc, merchant=m, category=other, category_source="model")
        for m in ("Café Blanc", "Cafe (Noir) & Co.*", "Café (Noir) & Co.")
    ]

    with CaptureQueriesContext(connection) as ctx:
        assert set_category(row.id, groceries.id, apply_to_similar=True) == 2
    assert _fresh(same).category_id == groceries.id
    for kept in near:
        assert _fresh(kept).category_id == other.id
    # A plain ASCII merchant can't fold to this one, so it isn't locked.
    assert near[1].id not in rows_locked_by(_similar_lock(ctx.captured_queries))


def test_the_fold_character_sets_match_this_python() -> None:
    """The prefilter is only safe while it knows every character `fold` maps into ASCII."""
    assert set(review.ASCII_SPACE) == {chr(i) for i in range(0x80) if chr(i).isspace()}
    assert set(review.FOLDS_INTO_ASCII) == {
        chr(i)
        for i in range(0x80, sys.maxunicode + 1)
        if chr(i).casefold().isascii() or chr(i).isspace()
    }


def test_pair_with_locks_the_debit_leg_first(acc: Account) -> None:
    # Every writer locks debits before credits (ledger.locking), so a pairing can't deadlock
    # with the flow-kind stage. Here the credit has the lower id.
    into = _txn(_account(), 2500, flow_kind="income")
    out = _txn(acc, -2500, review_reason="transfer_unmatched", needs_review=True)
    assert into.id < out.id
    with CaptureQueriesContext(connection) as ctx:
        pair_with(out.id, into.id)
    locks = [q["sql"] for q in ctx.captured_queries if "FOR UPDATE" in q["sql"]]
    assert locks
    order = locks[0].split("ORDER BY", 1)[1]
    assert order.index('"amount" >= 0') < order.index('"id"')


# --- pairing a purchase drops its refunds' auto links (#276) --------------------------------


def _purchase_with_refund(acc: Account, method: str) -> tuple[Transaction, Transaction]:
    """A converted purchase in November, and a converted refund the refunds stage linked."""
    groceries = _cat("Groceries")
    purchase = _converted(acc, -2500, category=groceries, category_source="rule")
    refund = _converted(
        acc,
        700,
        booked_on="2026-11-20",
        flow_kind="refund",
        category=groceries,
        category_source="refund",
    )
    RefundLinkFactory.create(refund_txn=refund, original_txn=purchase, method=method)
    return purchase, refund


NOVEMBER = (date(2026, 11, 1), date(2026, 11, 30))


def test_pairing_a_purchase_drops_its_auto_refund_links_at_once(acc: Account) -> None:
    """Paired as a transfer, the purchase is no spend, so its refund can't net any."""
    purchase, refund = _purchase_with_refund(acc, "auto")
    into = _converted(_account(), 2500, flow_kind="income")
    assert totals_between(*NOVEMBER).spend == 2500 - 700

    pair_with(purchase.id, into.id, require_pending=False)

    assert not RefundLink.objects.filter(refund_txn=refund).exists()
    got = _fresh(refund)
    assert got.flow_kind == "income"
    assert (got.category_id, got.category_source) == (None, "")
    assert got.updated_at > refund.updated_at
    assert totals_between(*NOVEMBER).spend == 0


def test_a_refund_outside_the_next_runs_window_stays_unlinked(acc: Account) -> None:
    """The refunds stage only revisits a link whose refund is in its window (item 414)."""
    purchase, refund = _purchase_with_refund(acc, "auto")
    into = _converted(_account(), 2500, flow_kind="income")

    pair_with(purchase.id, into.id, require_pending=False)
    later = StageContext(since=date(2026, 11, 21), until=date(2026, 11, 30))
    link_window(later)
    classify_window(later)

    assert not RefundLink.objects.filter(refund_txn=refund).exists()
    assert _fresh(refund).flow_kind == "income"
    assert totals_between(*NOVEMBER).spend == 0


def test_after_pairing_a_full_run_changes_nothing_on_the_refund(acc: Account) -> None:
    purchase, refund = _purchase_with_refund(acc, "auto")
    into = _converted(_account(), 2500, flow_kind="income")

    pair_with(purchase.id, into.id, require_pending=False)
    before = _fresh(refund)
    result = link_window(StageContext())
    classify_window(StageContext())

    assert result.counts["linked"] == 0
    after = _fresh(refund)
    assert (after.flow_kind, after.category_id, after.updated_at) == (
        before.flow_kind,
        before.category_id,
        before.updated_at,
    )


def test_pairing_a_purchase_with_a_hand_linked_refund_is_refused(acc: Account) -> None:
    purchase, refund = _purchase_with_refund(acc, "manual")
    into = _converted(_account(), 2500, flow_kind="income")

    with pytest.raises(ValidationError, match="refund linked by hand"):
        pair_with(purchase.id, into.id, require_pending=False)

    assert not TransferPair.objects.exists()
    assert RefundLink.objects.filter(refund_txn=refund, method="manual").exists()
    assert _fresh(refund).flow_kind == "refund"
    assert _fresh(purchase).flow_kind == "spend"


def test_a_refund_locked_by_eddie_keeps_its_kind_but_loses_the_link(acc: Account) -> None:
    purchase, refund = _purchase_with_refund(acc, "auto")
    Transaction.objects.filter(id=refund.id).update(flow_kind_locked=True)
    into = _converted(_account(), 2500, flow_kind="income")

    pair_with(purchase.id, into.id, require_pending=False)

    assert not RefundLink.objects.filter(refund_txn=refund).exists()
    got = _fresh(refund)
    assert (got.flow_kind, got.flow_kind_locked) == ("refund", True)


def test_pairing_locks_legs_and_refunds_in_one_debits_first_statement(acc: Account) -> None:
    # The refunds are credits with lower ids than the incoming leg. Locked after the legs,
    # they'd be taken out of id order, and the flow-kind stage locks credits in id order:
    # that deadlocks (ledger.locking).
    purchase, first = _purchase_with_refund(acc, "auto")
    second = _converted(acc, 300, flow_kind="refund", category_source="refund")
    RefundLinkFactory.create(refund_txn=second, original_txn=purchase, method="auto")
    into = _converted(_account(), 2500, flow_kind="income")
    assert first.id < second.id < into.id

    with CaptureQueriesContext(connection) as ctx:
        pair_with(into.id, purchase.id, require_pending=False)

    locks = [q["sql"] for q in ctx.captured_queries if "FOR UPDATE" in q["sql"]]
    debits_first = 'ORDER BY "ledger_transaction"."amount" >= 0 ASC, "ledger_transaction"."id" ASC'
    assert debits_first in locks[0], locks
    assert rows_locked_by(locks[0]) == {purchase.id, first.id, second.id, into.id}


def test_every_transaction_lock_in_pairing_is_debits_first(acc: Account) -> None:
    # Dropping the links locks the refunds again. A second statement in plain id order
    # would take a refund out of order if it wasn't among the rows already held.
    purchase, refund = _purchase_with_refund(acc, "auto")
    into = _converted(_account(), 2500, flow_kind="income")

    with CaptureQueriesContext(connection) as ctx:
        pair_with(into.id, purchase.id, require_pending=False)

    locks = [
        q["sql"]
        for q in ctx.captured_queries
        if "FOR UPDATE" in q["sql"] and 'FROM "ledger_transaction"' in q["sql"]
    ]
    assert len(locks) >= 2, locks
    for sql in locks:
        assert re.search(DEBITS_FIRST_LOCK, sql), sql
    assert not RefundLink.objects.filter(refund_txn=refund).exists()


def test_pairing_refuses_when_a_refund_was_linked_after_its_read(acc: Account) -> None:
    """A refund linked between the read and the lock isn't held, so it can't be locked late.

    Left linked, its purchase would be a transfer leg still netting a refund, and the next
    run only revisits it if the refund is in that run's window. So the pairing is refused
    and Eddie tries again, with nothing changed.
    """
    purchase, refund = _purchase_with_refund(acc, "auto")
    into = _converted(_account(), 2500, flow_kind="income")

    # The first read saw no refunds: the stage linked this one just after it.
    real = auto_refunds_of
    reads = iter([lambda ids: [], real])
    with (
        patch.object(legs, "auto_refunds_of", side_effect=lambda ids: next(reads)(ids)),
        pytest.raises(ReviewStale, match="refund"),
    ):
        pair_with(purchase.id, into.id, require_pending=False)

    assert not TransferPair.objects.exists()
    assert RefundLink.objects.filter(refund_txn=refund, method="auto").exists()
    got = _fresh(refund)
    assert (got.flow_kind, got.category_source) == ("refund", "refund")

    pair_with(purchase.id, into.id, require_pending=False)
    assert not RefundLink.objects.filter(refund_txn=refund).exists()


# --- a blank kind clears only the lock the form showed (#276) -------------------------------


def test_edit_clearing_the_kind_unlocks_a_row_still_unlocked(acc: Account) -> None:
    row = _txn(acc)
    edit_transaction(row.id, {"flow_kind": ""}, lock_shown=False)
    got = _fresh(row)
    assert (got.flow_kind, got.flow_kind_locked) == ("", False)


def test_edit_clearing_the_kind_of_a_row_locked_since_is_refused(acc: Account) -> None:
    row = _txn(acc)
    set_kind(row.id, "income", require_pending=False)

    with pytest.raises(review.KindLockedSince) as raised:
        edit_transaction(row.id, {"flow_kind": "", "description": "typed"}, lock_shown=False)

    assert isinstance(raised.value, SafeError)
    got = _fresh(row)
    assert (got.flow_kind, got.flow_kind_locked, got.description) == ("income", True, "")


def test_edit_that_unticks_the_lock_itself_needs_no_shown_value(acc: Account) -> None:
    row = _txn(acc, flow_kind_locked=True)
    edit_transaction(row.id, {"flow_kind": "", "flow_kind_locked": False})
    got = _fresh(row)
    assert (got.flow_kind, got.flow_kind_locked) == ("", False)
