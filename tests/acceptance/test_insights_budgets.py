"""A budget crossing 80% and 100% queues one alert each on the deployed stack."""

import uuid

from django.db.backends.base.base import BaseDatabaseWrapper


def test_budget_alerts_on_staging(db_connection: BaseDatabaseWrapper) -> None:
    from django.conf import settings
    from django.utils import timezone

    from connections.models import Account, Connection, Institution
    from insights.models import Budget
    from insights.stages import AlertsStage
    from ledger.models import Category, Transaction
    from ledger.pipeline import StageContext
    from ledger.stages import FlowKindStage
    from notify.models import Notification

    tag = uuid.uuid4().hex[:12]
    name = f"Acceptance Budget {tag}"
    currency = settings.REPORTING_CURRENCY
    today = timezone.localdate()
    month_start = today.replace(day=1)
    month = f"{month_start:%Y-%m}"
    parent = child = None
    institution = Institution.objects.create(name=name, country="", connector_type="manual")
    keys: list[str] = []
    try:
        parent = Category.objects.create(name=name, is_spend=True)
        child = Category.objects.create(name=f"{name} child", parent=parent, is_spend=True)
        keys = [f"budget:{parent.pk}:{month}:80", f"budget:{parent.pk}:{month}:100"]
        Budget.objects.create(category=parent, month=month_start, limit=10000, currency=currency)
        connection = Connection.objects.create(
            institution=institution, status=Connection.Status.ACTIVE
        )
        account = Account.objects.create(
            connection=connection,
            external_id="acceptance-budget",
            name="Synthetic current account",
            type="current",
            currency=currency,
        )

        def spend(minor: int) -> None:
            Transaction.objects.create(
                account=account,
                dedupe_hash=uuid.uuid4().hex,
                booked_on=today,
                amount=-minor,
                currency=currency,
                amount_reporting=-minor,
                reporting_currency=currency,
                merchant=f"Acceptance Shop {tag}",
                status=Transaction.Status.BOOKED,
                category=child,
                category_source=Transaction.CategorySource.MANUAL,
            )

        ctx = StageContext(connection_ids=(connection.id,))

        def run_stages() -> None:
            for stage in (FlowKindStage(), AlertsStage()):
                result = stage.run(ctx)
                assert result.ok, f"the {result.name} stage failed"

        def queued() -> list[str]:
            return sorted(
                Notification.objects.filter(dedupe_key__in=keys).values_list(
                    "dedupe_key", flat=True
                )
            )

        spend(8000)
        run_stages()
        assert queued() == [keys[0]], f"expected only the 80% alert, found {queued()}"

        spend(2500)
        run_stages()
        assert queued() == sorted(keys), f"expected the 80% and 100% alerts, found {queued()}"

        run_stages()
        assert queued() == sorted(keys), "a third run queued something new"
    finally:
        txn_ids = Transaction.objects.filter(
            account__connection__institution=institution
        ).values_list("pk", flat=True)
        large_keys = [f"large_txn:{pk}" for pk in txn_ids]
        Notification.objects.filter(dedupe_key__in=keys + large_keys).delete()
        Budget.objects.filter(category__name=name).delete()
        Transaction.objects.filter(account__connection__institution=institution).delete()
        Account.objects.filter(connection__institution=institution).delete()
        Connection.objects.filter(institution=institution).delete()
        institution.delete()
        if child is not None:
            child.delete()
        if parent is not None:
            parent.delete()
