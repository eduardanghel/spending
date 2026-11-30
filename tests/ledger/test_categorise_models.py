"""The columns the categorise stage writes (spec S4.2)."""

from collections.abc import Callable
from decimal import Decimal

import pytest
from django.db import IntegrityError, transaction

from ledger.domain import rules
from ledger.models import Transaction
from tests.factories import RuleFactory

pytestmark = pytest.mark.django_db


def test_category_confidence_must_be_between_0_and_1(
    make_txn: Callable[..., Transaction],
) -> None:
    for ok in (None, Decimal("0"), Decimal("1"), Decimal("0.500")):
        make_txn(category_confidence=ok)
    for bad in (Decimal("1.001"), Decimal("-0.001")):
        with pytest.raises(IntegrityError), transaction.atomic():
            make_txn(category_confidence=bad)


def test_new_transaction_columns_default_to_unset(make_txn: Callable[..., Transaction]) -> None:
    txn = make_txn()
    txn.refresh_from_db()
    assert txn.category_source == ""
    assert txn.category_rule is None
    assert txn.category_suggestion is None
    assert txn.category_confidence is None
    assert txn.category_review is False
    assert txn.category_attempts == 0


def test_rule_with_only_exact_merchant_is_valid() -> None:
    rule = RuleFactory.create(match_merchant_exact="synthetic shop", set_flow_kind="fee")
    rule.refresh_from_db()
    assert rule.confirmations == 0


def test_rule_with_no_condition_is_still_rejected() -> None:
    with pytest.raises(IntegrityError), transaction.atomic():
        RuleFactory.create(set_flow_kind="fee")


def test_category_source_choices_match_domain() -> None:
    domain = {
        rules.SOURCE_NONE,
        rules.SOURCE_RULE,
        rules.SOURCE_MODEL,
        rules.SOURCE_MANUAL,
        rules.SOURCE_REFUND,
    }
    assert set(Transaction.CategorySource.values) == domain
