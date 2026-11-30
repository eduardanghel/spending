"""A manual rule categorises rows through the real stages, checked on the deployed stack."""

import uuid
from collections.abc import Iterator, Mapping
from contextlib import contextmanager

from django.db.backends.base.base import BaseDatabaseWrapper


def test_rule_categorises_on_staging(db_connection: BaseDatabaseWrapper) -> None:
    import datetime as dt

    from django.conf import settings
    from django.utils import timezone

    from connections.models import Account, Connection, Institution
    from ledger.models import Category, Rule, Transaction
    from ledger.pipeline import StageContext
    from ledger.stages import CategoriseStage, FlowKindStage, FxStage

    token = uuid.uuid4().hex[:12]
    merchant = f"Acceptance Merchant {token}"
    category = Category.objects.get(parent__name="Groceries", name="Supermarket")
    institution = Institution.objects.create(
        name=f"Acceptance Rules {token}", country="", connector_type="file"
    )
    rule: Rule | None = None
    try:
        connection = Connection.objects.create(
            institution=institution, status=Connection.Status.ACTIVE
        )
        account = Account.objects.create(
            connection=connection,
            external_id=f"acceptance-rules-{token}",
            name="Synthetic current account",
            type="current",
            currency=settings.REPORTING_CURRENCY,
        )
        today = timezone.localdate()
        ids = []
        for n in range(2):
            row = Transaction.objects.create(
                account=account,
                dedupe_hash=f"acceptance-rules-{token}-{n}",
                booked_on=today - dt.timedelta(days=n),
                amount=-(1000 + n),
                currency=settings.REPORTING_CURRENCY,
                merchant=merchant,
            )
            ids.append(row.id)
        rule = Rule.objects.create(
            source=Rule.Source.MANUAL, match_merchant_exact=merchant, set_category=category
        )

        ctx = StageContext(connection_ids=(connection.id,))
        stages = (FxStage(), FlowKindStage(), CategoriseStage())

        def run_all() -> dict[str, Mapping[str, int]]:
            counts = {}
            for stage in stages:
                result = stage.run(ctx)
                assert result.ok, f"the {result.name} stage failed"
                counts[result.name] = result.counts
            return counts

        run_all()
        rows = list(Transaction.objects.filter(id__in=ids))
        assert len(rows) == 2
        for row in rows:
            assert row.category_id == category.id, "a row was not categorised by the rule"
            assert row.category_source == Transaction.CategorySource.RULE
            assert row.category_rule_id == rule.id
        stamps = {row.id: row.updated_at for row in rows}

        again = run_all()
        assert again["categorise"]["rule_applied"] == 0, "a second run reapplied the rule"
        for row in Transaction.objects.filter(id__in=ids):
            assert row.updated_at == stamps[row.id], "a second run rewrote a row"
    finally:
        if rule is not None:
            rule.delete()
        Transaction.objects.filter(account__connection__institution=institution).delete()
        Account.objects.filter(connection__institution=institution).delete()
        Connection.objects.filter(institution=institution).delete()
        institution.delete()


@contextmanager
def _synthetic_rows(token: str, merchant: str, count: int) -> Iterator[tuple[int, list[int]]]:
    """A synthetic connection with `count` booked spend rows for `merchant`, removed after.

    Yields the connection id and the row ids, newest first.
    """
    import datetime as dt

    from django.conf import settings
    from django.utils import timezone

    from connections.models import Account, Connection, Institution
    from ledger.models import Transaction

    institution = Institution.objects.create(
        name=f"Acceptance Rules {token}", country="", connector_type="file"
    )
    try:
        connection = Connection.objects.create(
            institution=institution, status=Connection.Status.ACTIVE
        )
        account = Account.objects.create(
            connection=connection,
            external_id=f"acceptance-rules-{token}",
            name="Synthetic current account",
            type="current",
            currency=settings.REPORTING_CURRENCY,
        )
        today = timezone.localdate()
        ids = [
            Transaction.objects.create(
                account=account,
                dedupe_hash=f"acceptance-rules-{token}-{n}",
                booked_on=today - dt.timedelta(days=n),
                amount=-(1000 + n),
                currency=settings.REPORTING_CURRENCY,
                merchant=merchant,
            ).id
            for n in range(count)
        ]
        yield connection.id, ids
    finally:
        Transaction.objects.filter(account__connection__institution=institution).delete()
        Account.objects.filter(connection__institution=institution).delete()
        Connection.objects.filter(institution=institution).delete()
        institution.delete()


def _sync(connection_id: int) -> dict[str, Mapping[str, int]]:
    """Run the stages a sync runs before categorising, then categorise, on one connection."""
    from ledger.pipeline import StageContext
    from ledger.stages import CategoriseStage, FlowKindStage, FxStage

    ctx = StageContext(connection_ids=(connection_id,))
    counts = {}
    for stage in (FxStage(), FlowKindStage(), CategoriseStage()):
        result = stage.run(ctx)
        assert result.ok, f"the {result.name} stage failed"
        counts[result.name] = result.counts
    return counts


def test_apply_to_similar_leaves_manual_rule_rows_on_staging(
    db_connection: BaseDatabaseWrapper,
) -> None:
    from ledger.domain.rules import fold
    from ledger.models import Category, Rule, Transaction
    from ledger.services.review import set_category

    token = uuid.uuid4().hex[:12]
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
        with _synthetic_rows(token, merchant, 3) as (connection_id, ids):
            _sync(connection_id)
            by_rule = list(Transaction.objects.filter(id__in=ids[1:]))
            assert all(r.category_rule_id == manual.id for r in by_rule), "the manual rule missed"
            stamps = {r.id: r.updated_at for r in by_rule}

            changed = set_category(ids[0], chosen.id, apply_to_similar=True, require_pending=False)
            assert changed == 1, "apply to similar moved rows a manual rule categorises"

            again = _sync(connection_id)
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

    token = uuid.uuid4().hex[:12]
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
        with _synthetic_rows(token, merchant, 2) as (connection_id, ids):
            _sync(connection_id)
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
