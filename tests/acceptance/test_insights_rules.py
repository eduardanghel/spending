"""A manual rule categorises rows through the real stages, checked on the deployed stack."""

import datetime as dt
from collections.abc import Mapping
from typing import TYPE_CHECKING

from django.db.backends.base.base import BaseDatabaseWrapper

from tests.acceptance.insights_data import (
    add_raw_transaction,
    new_tag,
    run_stages,
    synthetic_account,
)

if TYPE_CHECKING:
    from connections.models import Account


def _spend_rows(account: "Account", merchant: str, count: int) -> list[int]:
    """`count` booked spend rows for `merchant`, one a day back from today. Gives the row
    ids, newest first."""
    from django.utils import timezone

    today = timezone.localdate()
    return [
        add_raw_transaction(
            account, amount=-(1000 + n), day=today - dt.timedelta(days=n), merchant=merchant
        ).id
        for n in range(count)
    ]


def _sync(connection_id: int) -> dict[str, Mapping[str, int]]:
    """Run the stages a sync runs before categorising, then categorise, on one connection."""
    from ledger.stages import CategoriseStage, FlowKindStage, FxStage

    return run_stages(connection_id, FxStage(), FlowKindStage(), CategoriseStage())


def test_rule_categorises_on_staging(db_connection: BaseDatabaseWrapper) -> None:
    from ledger.models import Category, Rule, Transaction

    merchant = f"Acceptance Merchant {new_tag()}"
    category = Category.objects.get(parent__name="Groceries", name="Supermarket")
    with synthetic_account("Rules", connector_type="file") as account:
        ids = _spend_rows(account, merchant, 2)
        rule = Rule.objects.create(
            source=Rule.Source.MANUAL, match_merchant_exact=merchant, set_category=category
        )
        try:
            _sync(account.connection_id)
            rows = list(Transaction.objects.filter(id__in=ids))
            assert len(rows) == 2
            for row in rows:
                assert row.category_id == category.id, "a row was not categorised by the rule"
                assert row.category_source == Transaction.CategorySource.RULE
                assert row.category_rule_id == rule.id
            stamps = {row.id: row.updated_at for row in rows}

            again = _sync(account.connection_id)
            assert again["categorise"]["rule_applied"] == 0, "a second run reapplied the rule"
            for row in Transaction.objects.filter(id__in=ids):
                assert row.updated_at == stamps[row.id], "a second run rewrote a row"
        finally:
            rule.delete()


def test_apply_to_similar_leaves_manual_rule_rows_on_staging(
    db_connection: BaseDatabaseWrapper,
) -> None:
    from ledger.domain.rules import fold
    from ledger.models import Category, Rule, Transaction
    from ledger.services.review import set_category

    token = new_tag()
    merchant = f"Acceptance Manual {token}"
    supermarket = Category.objects.get(parent__name="Groceries", name="Supermarket")
    chosen = Category.objects.filter(parent__isnull=False).exclude(id=supermarket.id).first()
    assert chosen is not None, "staging has only one child category"
    manual = Rule.objects.create(
        source=Rule.Source.MANUAL,
        match_merchant_regex=rf"^acceptance manual {token}$",
        set_category=supermarket,
    )
    try:
        with synthetic_account("Rules", connector_type="file") as account:
            ids = _spend_rows(account, merchant, 3)
            _sync(account.connection_id)
            by_rule = list(Transaction.objects.filter(id__in=ids[1:]))
            assert all(r.category_rule_id == manual.id for r in by_rule), "the manual rule missed"
            stamps = {r.id: r.updated_at for r in by_rule}

            changed = set_category(ids[0], chosen.id, apply_to_similar=True, require_pending=False)
            assert changed == 1, "apply to similar moved rows a manual rule categorises"

            again = _sync(account.connection_id)
            assert again["categorise"]["rule_applied"] == 0, "the sync after it moved rows"
            for row in Transaction.objects.filter(id__in=ids[1:]):
                assert row.category_rule_id == manual.id
                assert row.category_id == supermarket.id
                assert row.updated_at == stamps[row.id], "a row was rewritten"
    finally:
        Rule.objects.filter(
            source=Rule.Source.LEARNED, match_merchant_exact=fold(merchant)
        ).delete()
        manual.delete()


def test_admin_learned_rule_is_stored_folded_on_staging(
    db_connection: BaseDatabaseWrapper,
) -> None:
    from django.contrib import admin
    from django.contrib.auth import get_user_model
    from django.test import RequestFactory

    from ledger.domain.rules import fold
    from ledger.models import Category, Rule, Transaction
    from ledger.services.review import set_category

    token = new_tag()
    merchant = f"Acceptance Learned {token}"
    category = Category.objects.get(parent__name="Groceries", name="Supermarket")
    # The admin's own add form, as Eddie would fill it in.
    request = RequestFactory().get("/")
    request.user = get_user_model()(is_active=True, is_staff=True, is_superuser=True)
    form_class = admin.site._registry[Rule].get_form(request)
    form = form_class(
        data={
            "match_merchant_exact": f"  acceptance  LEARNED {token} ",
            "set_category": str(category.id),
            "priority": "0",
            "source": "learned",
            "is_active": "on",
        }
    )
    assert form.is_valid(), form.errors
    rule = form.save()
    try:
        rule.refresh_from_db()
        assert rule.match_merchant_exact == fold(merchant), "the rule was not stored folded"
        with synthetic_account("Rules", connector_type="file") as account:
            ids = _spend_rows(account, merchant, 2)
            _sync(account.connection_id)
            row = Transaction.objects.get(id=ids[1])
            assert (row.category_rule_id, row.category_id) == (rule.id, category.id)

            set_category(ids[0], category.id, require_pending=False)
            learned = Rule.objects.filter(
                source=Rule.Source.LEARNED, match_merchant_exact=fold(merchant)
            )
            assert list(learned.values_list("id", flat=True)) == [rule.id], "a duplicate rule"
    finally:
        rule.delete()
        # A duplicate the service made, if the check above failed.
        Rule.objects.filter(
            source=Rule.Source.LEARNED, match_merchant_exact=fold(merchant)
        ).delete()
