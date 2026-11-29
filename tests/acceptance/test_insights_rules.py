"""A manual rule categorises rows through the real stages, checked on the deployed stack."""

import uuid
from collections.abc import Mapping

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
