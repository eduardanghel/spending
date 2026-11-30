"""The real Gemini model categorises synthetic rows through the real stages, on staging."""

import pytest
from django.db.backends.base.base import BaseDatabaseWrapper

from tests.acceptance.insights_data import (
    add_raw_transaction,
    new_tag,
    run_stages,
    synthetic_account,
)


def test_real_model_categorises_synthetic_rows(db_connection: BaseDatabaseWrapper) -> None:
    import datetime as dt

    from django.conf import settings
    from django.utils import timezone

    from ledger.models import Transaction
    from ledger.stages import CategoriseStage, FlowKindStage, FxStage

    if not settings.CATEGORISER_MODEL:
        if settings.ENVIRONMENT in ("staging", "prod"):
            pytest.fail(f"CATEGORISER_MODEL is not set on {settings.ENVIRONMENT}; cannot check")
        pytest.skip("no CATEGORISER_MODEL; the real model is only called on staging")

    token = new_tag()
    with synthetic_account("Categoriser", connector_type="file") as account:
        today = timezone.localdate()
        merchants = (
            (f"Acceptance Bakery {token}", "5462"),
            (f"Acceptance Rail {token}", "4111"),
        )
        ids = [
            add_raw_transaction(
                account,
                amount=-(450 + n),
                day=today - dt.timedelta(days=n),
                merchant=merchant,
                mcc=mcc,
                country="GB",
            ).id
            for n, (merchant, mcc) in enumerate(merchants)
        ]

        counts = run_stages(account.connection_id, FxStage(), FlowKindStage(), CategoriseStage())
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
