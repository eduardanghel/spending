"""Budgets on the deployed stack: alerts at 80% and 100%, and lines that count spend once."""

import pytest
from django.db.backends.base.base import BaseDatabaseWrapper

from spending.money import minor_exponent
from tests.acceptance.api_helpers import read, retry
from tests.acceptance.conftest import Fetch
from tests.acceptance.insights_data import (
    add_raw_transaction,
    add_transaction,
    monthly_budget,
    new_tag,
    run_stages,
    synthetic_account,
    synthetic_category,
)


def test_budget_alerts_on_staging(db_connection: BaseDatabaseWrapper) -> None:
    from django.conf import settings
    from django.utils import timezone

    from insights.stages import AlertsStage
    from ledger.models import Transaction
    from ledger.stages import FlowKindStage
    from notify.models import Notification

    currency = settings.REPORTING_CURRENCY
    merchant = f"Acceptance Shop {new_tag()}"
    today = timezone.localdate()
    month_start = today.replace(day=1)
    month = f"{month_start:%Y-%m}"
    with (
        synthetic_category("Acceptance Budget") as parent,
        synthetic_category("Acceptance Budget child", parent=parent) as child,
        synthetic_account("Budget") as account,
        monthly_budget(parent, month_start, 10000),
    ):
        keys = [f"budget:{parent.pk}:{month}:80", f"budget:{parent.pk}:{month}:100"]

        def spend(minor: int) -> None:
            add_raw_transaction(
                account,
                amount=-minor,
                day=today,
                merchant=merchant,
                currency=currency,
                amount_reporting=-minor,
                reporting_currency=currency,
                status=Transaction.Status.BOOKED,
                category=child,
                category_source=Transaction.CategorySource.MANUAL,
            )

        def run() -> None:
            run_stages(account.connection_id, FlowKindStage(), AlertsStage())

        def queued() -> list[str]:
            return sorted(
                Notification.objects.filter(dedupe_key__in=keys).values_list(
                    "dedupe_key", flat=True
                )
            )

        try:
            spend(8000)
            run()
            assert queued() == [keys[0]], f"expected only the 80% alert, found {queued()}"

            spend(2500)
            run()
            assert queued() == sorted(keys), f"expected the 80% and 100% alerts, found {queued()}"

            run()
            assert queued() == sorted(keys), "a third run queued something new"
        finally:
            txn_ids = Transaction.objects.filter(account=account).values_list("pk", flat=True)
            large_keys = [f"large_txn:{pk}" for pk in txn_ids]
            Notification.objects.filter(dedupe_key__in=keys + large_keys).delete()


@pytest.mark.usefixtures("sync_lock")
def test_budgeted_child_spend_shows_once_on_staging(fetch: Fetch, api_token: str) -> None:
    """A parent's `unbudgeted` line leaves out what its budgeted child's line already shows.

    The categories are new and tagged, so nothing else on staging spends in them and the
    amounts are exact. The sync lock keeps a real sync from recategorising the rows.

    The month is fixed to the one the rows were written in, so a server whose clock has
    already rolled into the next month still reports that month in full. Each read is
    retried, so a request that fails around the rollover (or a deploy) doesn't fail the test."""
    from django.utils import timezone

    today = timezone.localdate()
    month = f"{today:%Y-%m}"
    with (
        synthetic_category("Acceptance Budget Parent") as parent,
        synthetic_category("Acceptance Budget Kept", parent=parent) as budgeted,
        synthetic_category("Acceptance Budget Loose", parent=parent) as loose,
        synthetic_account("Budget Children") as account,
        monthly_budget(budgeted, today.replace(day=1), 10000),
    ):

        def lines() -> dict[int, dict[str, object]]:
            body = read(fetch, api_token, f"/api/v1/budgets?month={month}")
            assert body["month"] == month, f"asked for {month}, got {body['month']}"
            return {line["category"]["id"]: line for line in body["lines"]}

        def money(minor: int) -> dict[str, object]:
            return {
                "amount": minor,
                "currency": account.currency,
                "exponent": minor_exponent(account.currency),
            }

        # All of the parent's spend sits in its budgeted child: no unbudgeted line.
        add_transaction(account, amount=-3000, day=today, merchant="Shop", category=budgeted)

        def only_the_child() -> None:
            found = lines()
            assert budgeted.id in found, "the budgeted child has no line"
            assert found[budgeted.id]["spent"] == money(3000)
            assert parent.id not in found, "the parent showed the budgeted child's spend again"

        retry(only_the_child)

        # Spend in the other child too: the parent's line is that child's spend only.
        add_transaction(account, amount=-1200, day=today, merchant="Shop", category=loose)

        def child_and_parent() -> None:
            found = lines()
            assert budgeted.id in found, "the budgeted child has no line"
            assert parent.id in found, "the parent has no unbudgeted line"
            assert found[budgeted.id]["spent"] == money(3000)
            line = found[parent.id]
            assert (line["status"], line["spent"]) == ("unbudgeted", money(1200))

        retry(child_and_parent)
