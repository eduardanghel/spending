"""A card refund links to its purchase through the real stages, checked on the deployed stack."""

import uuid
from collections.abc import Mapping

from django.db.backends.base.base import BaseDatabaseWrapper


def test_refund_links_on_staging(db_connection: BaseDatabaseWrapper) -> None:
    import datetime as dt

    from django.conf import settings
    from django.utils import timezone

    from connections.models import Account, Connection, Institution
    from ledger.models import Category, RefundLink, Rule, Transaction
    from ledger.pipeline import StageContext
    from ledger.stages import (
        CategoriseStage,
        FlowKindStage,
        FxStage,
        RefundsStage,
        TransfersStage,
    )

    token = uuid.uuid4().hex[:12]
    merchant = f"Acceptance Shop {token}"
    category = Category.objects.get(parent__name="Shopping", name="General merchandise")
    institution = Institution.objects.create(
        name=f"Acceptance Refunds {token}", country="", connector_type="file"
    )
    rule: Rule | None = None
    try:
        connection = Connection.objects.create(
            institution=institution, status=Connection.Status.ACTIVE
        )
        card = Account.objects.create(
            connection=connection,
            external_id=f"acceptance-refunds-{token}",
            name="Synthetic card",
            type="card",
            currency=settings.REPORTING_CURRENCY,
        )
        today = timezone.localdate()
        purchase = Transaction.objects.create(
            account=card,
            dedupe_hash=f"acceptance-refunds-{token}-purchase",
            booked_on=today - dt.timedelta(days=10),
            amount=-4000,
            currency=settings.REPORTING_CURRENCY,
            merchant=merchant,
        )
        credit = Transaction.objects.create(
            account=card,
            dedupe_hash=f"acceptance-refunds-{token}-credit",
            booked_on=today,
            amount=1500,
            currency=settings.REPORTING_CURRENCY,
            merchant=merchant,
        )
        rule = Rule.objects.create(
            source=Rule.Source.MANUAL, match_merchant_exact=merchant, set_category=category
        )

        ctx = StageContext(connection_ids=(connection.id,))
        stages = (FxStage(), TransfersStage(), FlowKindStage(), CategoriseStage(), RefundsStage())

        def run_all() -> dict[str, Mapping[str, int]]:
            counts = {}
            for stage in stages:
                result = stage.run(ctx)
                assert result.ok, f"the {result.name} stage failed"
                counts[result.name] = result.counts
            return counts

        first = run_all()
        assert first["refunds"]["linked"] == 1, "the credit was not linked to its purchase"

        second = run_all()
        assert second["refunds"]["linked"] == 0, "a second run linked again"
        assert second["refunds"]["kept"] == 1, "a second run did not keep the link"
        assert second["refunds"]["removed"] == 0, "a second run removed the link"

        links = list(RefundLink.objects.filter(refund_txn=credit))
        assert len(links) == 1, "the credit should have exactly one refund link"
        assert links[0].original_txn_id == purchase.id
        assert links[0].method == "auto"
        got = Transaction.objects.get(id=credit.id)
        assert got.flow_kind == "refund", "the linked credit did not become a refund"
        assert got.category_id == category.id, "the refund did not take the purchase's category"
        assert got.category_source == Transaction.CategorySource.REFUND
        assert (got.review_reason, got.needs_review) == ("", False)
        bought = Transaction.objects.get(id=purchase.id)
        assert (bought.flow_kind, bought.category_id) == ("spend", category.id)
    finally:
        if rule is not None:
            rule.delete()
        RefundLink.objects.filter(refund_txn__account__connection__institution=institution).delete()
        Transaction.objects.filter(account__connection__institution=institution).delete()
        Account.objects.filter(connection__institution=institution).delete()
        Connection.objects.filter(institution=institution).delete()
        institution.delete()
