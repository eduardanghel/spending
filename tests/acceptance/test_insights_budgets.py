"""Budgets on the deployed stack: alerts at 80% and 100%, and lines that count spend once."""

import uuid

import pytest
from django.db.backends.base.base import BaseDatabaseWrapper

from tests.acceptance.conftest import Fetch
from tests.acceptance.insights_data import (
    add_transaction,
    monthly_budget,
    synthetic_account,
    synthetic_category,
)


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


@pytest.mark.usefixtures("sync_lock")
def test_budgeted_child_spend_shows_once_on_staging(fetch: Fetch, api_token: str) -> None:
    """A parent's `unbudgeted` line leaves out what its budgeted child's line already shows.

    The categories are new and tagged, so nothing else on staging spends in them and the
    amounts are exact. The sync lock keeps a real sync from recategorising the rows."""
    from django.utils import timezone

    today = timezone.localdate()
    month = today.replace(day=1)
    with (
        synthetic_category("Acceptance Budget Parent") as parent,
        synthetic_category("Acceptance Budget Kept", parent=parent) as budgeted,
        synthetic_category("Acceptance Budget Loose", parent=parent) as loose,
        synthetic_account("Budget Children") as account,
        monthly_budget(budgeted, month, 10000),
    ):

        def lines() -> dict[int, dict[str, object]]:
            resp = fetch(
                f"/api/v1/budgets?month={month:%Y-%m}",
                headers={"Authorization": f"Bearer {api_token}"},
            )
            assert resp.status == 200, f"/api/v1/budgets got {resp.status}"
            return {line["category"]["id"]: line for line in resp.body["lines"]}

        def money(minor: int) -> dict[str, object]:
            return {"amount": minor, "currency": account.currency}

        # All of the parent's spend sits in its budgeted child: no unbudgeted line.
        add_transaction(account, amount=-3000, day=today, merchant="Shop", category=budgeted)
        found = lines()
        assert found[budgeted.id]["spent"] == money(3000)
        assert parent.id not in found, "the parent showed the budgeted child's spend again"

        # Spend in the other child too: the parent's line is that child's spend only.
        add_transaction(account, amount=-1200, day=today, merchant="Shop", category=loose)
        found = lines()
        assert found[budgeted.id]["spent"] == money(3000)
        line = found[parent.id]
        assert (line["status"], line["spent"]) == ("unbudgeted", money(1200))
