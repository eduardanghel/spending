"""The real Gemini model categorises synthetic rows through the real stages, on staging."""

import uuid

import pytest
from django.db.backends.base.base import BaseDatabaseWrapper


def test_real_model_categorises_synthetic_rows(db_connection: BaseDatabaseWrapper) -> None:
    import datetime as dt

    from django.conf import settings
    from django.utils import timezone

    from connections.models import Account, Connection, Institution
    from ledger.models import Transaction
    from ledger.pipeline import StageContext
    from ledger.stages import CategoriseStage, FlowKindStage, FxStage

    if not settings.CATEGORISER_MODEL:
        if settings.ENVIRONMENT in ("staging", "prod"):
            pytest.fail(f"CATEGORISER_MODEL is not set on {settings.ENVIRONMENT}; cannot check")
        pytest.skip("no CATEGORISER_MODEL; the real model is only called on staging")

    token = uuid.uuid4().hex[:12]
    institution = Institution.objects.create(
        name=f"Acceptance Categoriser {token}", country="", connector_type="file"
    )
    try:
        connection = Connection.objects.create(
            institution=institution, status=Connection.Status.ACTIVE
        )
        account = Account.objects.create(
            connection=connection,
            external_id=f"acceptance-categoriser-{token}",
            name="Synthetic current account",
            type="current",
            currency=settings.REPORTING_CURRENCY,
        )
        today = timezone.localdate()
        merchants = (
            (f"Acceptance Bakery {token}", "5462"),
            (f"Acceptance Rail {token}", "4111"),
        )
        ids = []
        for n, (merchant, mcc) in enumerate(merchants):
            row = Transaction.objects.create(
                account=account,
                dedupe_hash=f"acceptance-categoriser-{token}-{n}",
                booked_on=today - dt.timedelta(days=n),
                amount=-(450 + n),
                currency=settings.REPORTING_CURRENCY,
                merchant=merchant,
                mcc=mcc,
                country="GB",
            )
            ids.append(row.id)

        ctx = StageContext(connection_ids=(connection.id,))
        counts = {}
        for stage in (FxStage(), FlowKindStage(), CategoriseStage()):
            result = stage.run(ctx)
            assert result.ok, f"the {result.name} stage failed"
            counts[result.name] = result.counts
        assert counts["categorise"]["model_failed"] == 0, "the model call failed"

        rows = list(
            Transaction.objects.filter(id__in=ids).select_related("category", "category_suggestion")
        )
        assert len(rows) == 2
        for row in rows:
            if row.category_source == Transaction.CategorySource.MODEL:
                assert row.category is not None
                assert row.category.is_spend, "the model chose a non-spend category for spend"
            else:
                assert row.category_review, "a row was neither categorised nor queued for review"
                assert row.category_suggestion is not None
                assert row.category_suggestion.is_spend, "the suggestion is outside the spend tree"
    finally:
        Transaction.objects.filter(account__connection__institution=institution).delete()
        Account.objects.filter(connection__institution=institution).delete()
        Connection.objects.filter(institution=institution).delete()
        institution.delete()
