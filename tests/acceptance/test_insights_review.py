"""The review inbox lists what needs a decision and resolving it sticks, on the deployed stack."""

import pytest
from django.db.backends.base.base import BaseDatabaseWrapper

from spending.money import minor_exponent
from tests.acceptance.api_helpers import read, retry
from tests.acceptance.conftest import Fetch
from tests.acceptance.insights_data import (
    add_raw_transaction,
    add_transaction,
    ensure_current_rate,
    foreign_currency,
    in_reporting,
    new_tag,
    run_stages,
    synthetic_account,
    synthetic_subscription,
)

# A sync running mid-test could re-run stages over the synthetic rows and change them.
pytestmark = pytest.mark.usefixtures("sync_lock")


def test_review_inbox_on_staging(db_connection: BaseDatabaseWrapper) -> None:
    import datetime as dt
    from decimal import Decimal

    from django.utils import timezone

    from insights.models import Subscription
    from insights.selectors import ReviewItem, cursor, review_items
    from insights.services.review import resolve
    from ledger.domain.rules import fold
    from ledger.models import Category, Rule, Transaction
    from ledger.stages import FlowKindStage

    def inbox() -> dict[str, ReviewItem]:
        """Every waiting item, paged by cursor so a full inbox can't hide ours."""
        found: dict[str, ReviewItem] = {}
        before = None
        while page := review_items(limit=500, before=before):
            found.update((item.id, item) for item in page)
            before = cursor(page[-1])
        return found

    token = new_tag()
    merchant = f"Acceptance Review {token}"
    transfer_merchant = f"Acceptance Mover {token}"
    category = Category.objects.get(parent__name="Groceries", name="Supermarket")
    today = timezone.localdate()
    with (
        synthetic_account("Review", connector_type="file") as account,
        synthetic_subscription(
            account,
            interval_days=30,
            typical_amount=999,
            status=Subscription.Status.NEW,
            last_seen=today,
        ) as subscription,
    ):
        try:
            category_row = add_raw_transaction(
                account,
                amount=-1234,
                day=today,
                merchant=merchant,
                flow_kind="spend",
                flow_hint="",
                category_review=True,
                category_suggestion=category,
                category_confidence=Decimal("0.500"),
            )
            transfer_row = add_raw_transaction(
                account,
                amount=-5678,
                day=today - dt.timedelta(days=1),
                merchant=transfer_merchant,
                flow_hint="transfer",
            )

            run_stages(account.connection_id, FlowKindStage())
            category_row.refresh_from_db()
            transfer_row.refresh_from_db()
            assert category_row.category_review, "the flow stage cleared the category review"
            assert transfer_row.review_reason == "transfer_unmatched"

            category_id = f"txn:{category_row.id}"
            transfer_id = f"txn:{transfer_row.id}"
            sub_id = f"sub:{subscription.id}"
            items = inbox()
            assert items[category_id].kind == "category"
            assert items[category_id].suggestion_id == category.id
            assert items[transfer_id].kind == "transfer_unmatched"
            assert items[sub_id].kind == "subscription_new"

            resolve(category_id, "set_category", category_id=category.id)
            resolve(transfer_id, "set_kind", kind="spend")
            resolve(sub_id, "dismiss")

            left = {category_id, transfer_id, sub_id} & inbox().keys()
            assert not left, f"resolved items are still waiting: {sorted(left)}"

            category_row.refresh_from_db()
            assert category_row.category_id == category.id
            assert category_row.category_source == Transaction.CategorySource.MANUAL
            transfer_row.refresh_from_db()
            assert transfer_row.flow_kind == "spend"
            assert transfer_row.flow_kind_locked
            assert transfer_row.review_reason == ""
            subscription.refresh_from_db()
            assert subscription.status == Subscription.Status.DISMISSED

            learned = Rule.objects.get(
                source=Rule.Source.LEARNED, match_merchant_exact=fold(merchant)
            )
            assert learned.set_category_id == category.id
            assert learned.confirmations == 1
        finally:
            Rule.objects.filter(
                source=Rule.Source.LEARNED, match_merchant_exact=fold(merchant)
            ).delete()


def test_foreign_review_items_in_reporting_currency_on_staging(
    fetch: Fetch, api_token: str
) -> None:
    from decimal import Decimal

    from django.conf import settings
    from django.utils import timezone

    from insights.models import Subscription
    from ledger.models import Transaction

    currency = foreign_currency()
    ensure_current_rate(currency)
    reporting = settings.REPORTING_CURRENCY
    today = timezone.localdate()
    with (
        synthetic_account("Foreign Review", currency=currency) as account,
        synthetic_subscription(
            account,
            interval_days=30,
            typical_amount=999,
            status=Subscription.Status.NEW,
            last_seen=today,
        ) as subscription,
    ):
        # A row the FX stage has converted: the inbox shows the stored amount as it is.
        row = add_transaction(
            account,
            amount=-1000,
            day=today,
            merchant=f"Acceptance Foreign Review {new_tag()}",
            category_review=True,
            amount_reporting=-861,
            reporting_currency=reporting,
            fx_rate=Decimal("0.861"),
            fx_source=Transaction.FxSource.ECB,
        )
        wanted = {f"txn:{row.id}", f"sub:{subscription.id}"}

        def check() -> None:
            page = read(fetch, api_token, "/api/v1/review?limit=100")
            assert isinstance(page["unconverted"], int)
            found = {r["id"]: r for r in page["results"]}
            while wanted - found.keys() and page["next"]:
                page = read(fetch, api_token, page["next"])
                found.update((r["id"], r) for r in page["results"])
            assert wanted <= found.keys(), f"missing from the inbox: {wanted - found.keys()}"
            txn = found[f"txn:{row.id}"]
            assert txn["amount"] == {
                "amount": -1000,
                "currency": currency,
                "exponent": minor_exponent(currency),
            }
            assert txn["amount_reporting"] == {
                "amount": -861,
                "currency": reporting,
                "exponent": minor_exponent(reporting),
            }
            sub = found[f"sub:{subscription.id}"]
            assert sub["amount"] == {
                "amount": -999,
                "currency": currency,
                "exponent": minor_exponent(currency),
            }
            assert sub["amount_reporting"] == in_reporting(-999, currency)

        retry(check)


def test_resolving_an_unknown_item_answers_what_the_schema_says(
    fetch: Fetch, api_token: str
) -> None:
    # No row has this id (ids are positive and far below 2**62), and "nope" isn't an id at all.
    headers = {"Authorization": f"Bearer {api_token}"}
    schema = fetch("/api/v1/schema", headers=headers)
    assert isinstance(schema.body, dict), f"/api/v1/schema got {schema.status}"
    (resolve,) = [
        op
        for item in schema.body["paths"].values()
        for op in item.values()
        if op["operationId"] == "review_resolve"
    ]
    assert "409" in resolve["responses"], sorted(resolve["responses"])
    for item_id in (f"txn:{2**62}", "sub:0", "nope"):
        resp = fetch(
            f"/api/v1/review/{item_id}/resolve",
            headers=headers,
            json_body={"action": "set_kind", "kind": "spend"}
            if item_id.startswith("txn")
            else {"action": "dismiss"},
            method="POST",
        )
        assert resp.status == 409, f"{item_id} got {resp.status}"
        assert isinstance(resp.body, dict) and resp.body.get("detail"), resp.body
