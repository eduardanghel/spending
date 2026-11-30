"""The insight endpoints on the deployed stack agree with their selectors.

Each test builds synthetic data, reads the endpoint with a minted token and compares the
whole body with what the selector says now. It then checks that the synthetic rows show up
with exactly the values they were built with. Staging holds other data and a sync can
write while a test runs, so a mismatch is retried before it fails.
"""

import datetime as dt
import json
import time
from collections.abc import Callable
from typing import Any

import pytest

from tests.acceptance.conftest import Fetch
from tests.acceptance.insights_data import (
    add_debt_terms,
    add_transaction,
    monthly_budget,
    new_tag,
    synthetic_account,
    synthetic_category,
    synthetic_subscription,
    synthetic_trip,
)

ATTEMPTS = 3
RETRY_PAUSE_SECONDS = 2

# A real sync can end or recategorise our rows mid-test, and a retry can't undo that.
pytestmark = pytest.mark.usefixtures("sync_lock")


def retry(check: Callable[[], None]) -> None:
    """Run a check that reads moving data; only the last failure counts."""
    for attempt in range(ATTEMPTS):
        try:
            return check()
        except AssertionError:
            if attempt == ATTEMPTS - 1:
                raise
            time.sleep(RETRY_PAUSE_SECONDS)


def wire(serializer: Any) -> Any:
    """What the selector's result looks like as JSON on the wire."""
    from rest_framework.renderers import JSONRenderer

    return json.loads(JSONRenderer().render(serializer.data))


def money_is_int(value: Any, path: str = "body") -> None:
    """Every `{amount, currency}` in a body has an int amount, so no float slipped in."""
    if isinstance(value, dict):
        if "amount" in value and "currency" in value:
            assert type(value["amount"]) is int, f"{path}.amount {value['amount']!r} is not an int"
        for key, inner in value.items():
            money_is_int(inner, f"{path}.{key}")
    elif isinstance(value, list):
        for n, inner in enumerate(value):
            money_is_int(inner, f"{path}[{n}]")


def money(amount: int) -> dict[str, Any]:
    from django.conf import settings

    return {"amount": amount, "currency": settings.REPORTING_CURRENCY}


def read(fetch: Fetch, token: str, path: str) -> Any:
    resp = fetch(path, headers={"Authorization": f"Bearer {token}"})
    assert resp.status == 200, f"{path} got {resp.status}"
    money_is_int(resp.body)
    return resp.body


def test_review_on_staging(fetch: Fetch, api_token: str) -> None:
    from decimal import Decimal

    from django.utils import timezone

    from insights.api.serializers import ReviewItemSerializer
    from insights.models import Subscription
    from insights.selectors import review_count, review_items
    from ledger.models import Category

    today = timezone.localdate()
    suggestion = Category.objects.get(parent__name="Groceries", name="Supermarket")
    with (
        synthetic_account("Insight Review") as account,
        synthetic_subscription(
            account,
            interval_days=30,
            typical_amount=999,
            status=Subscription.Status.NEW,
            last_seen=today,
        ) as subscription,
    ):
        row = add_transaction(
            account,
            amount=-1234,
            day=today,
            merchant=f"Acceptance Review {new_tag()}",
            category_review=True,
            category_suggestion=suggestion,
            category_confidence=Decimal("0.500"),
        )
        wanted = {f"txn:{row.id}", f"sub:{subscription.id}"}

        def check() -> None:
            want = review_items(limit=100)
            want_count = review_count()
            body = read(fetch, api_token, "/api/v1/review?limit=100")
            assert body["count"] == want_count, f"count {body['count']} vs {want_count}"
            assert body["results"] == wire(ReviewItemSerializer(want, many=True))
            # Our items may sit past page 1 on a busy inbox, so follow `next`.
            found = {r["id"]: r for r in body["results"]}
            page = body
            while wanted - found.keys() and page["next"]:
                page = read(fetch, api_token, page["next"])
                found.update((r["id"], r) for r in page["results"])
            assert wanted <= found.keys(), f"missing from the inbox: {wanted - found.keys()}"
            txn = found[f"txn:{row.id}"]
            assert (txn["kind"], txn["transaction_id"], txn["subscription_id"]) == (
                "category",
                row.id,
                None,
            )
            assert txn["amount"] == money(-1234)
            assert (txn["suggestion_id"], txn["confidence"]) == (suggestion.id, "0.500")
            sub = found[f"sub:{subscription.id}"]
            assert (sub["kind"], sub["transaction_id"], sub["subscription_id"]) == (
                "subscription_new",
                None,
                subscription.id,
            )
            assert sub["amount"] == money(-999)

        retry(check)


def test_review_count_and_unconverted_match_its_pages_on_staging(
    fetch: Fetch, api_token: str
) -> None:
    from django.utils import timezone

    today = timezone.localdate()
    tag = new_tag()
    with synthetic_account("Review Totals") as account:
        # One waiting row with a reporting amount and two without, so a skewed
        # `unconverted` shows even on an inbox whose other items are all converted.
        unconverted: dict[str, Any] = {"amount_reporting": None, "reporting_currency": ""}
        rows = [
            add_transaction(
                account,
                amount=-(1100 + n),
                day=today,
                merchant=f"Acceptance Totals {tag}",
                category_review=True,
                **({} if n == 0 else unconverted),
            )
            for n in range(3)
        ]
        ours = {f"txn:{r.id}" for r in rows}

        def check() -> None:
            # A small page size, so the walk follows `next` even on a quiet inbox.
            page = read(fetch, api_token, "/api/v1/review?limit=2")
            first = (page["count"], page["unconverted"])
            items = list(page["results"])
            while page["next"]:
                page = read(fetch, api_token, page["next"])
                items += page["results"]
            ids = [i["id"] for i in items]
            assert len(ids) == len(set(ids)), "an item was listed on two pages"
            assert ours <= set(ids), f"missing from the inbox: {ours - set(ids)}"
            mine = {i["id"]: i["amount_reporting"] for i in items if i["id"] in ours}
            assert sum(v is None for v in mine.values()) == 2, mine
            unconverted = sum(1 for i in items if i["amount_reporting"] is None)
            assert first == (len(items), unconverted), (
                f"count/unconverted {first} vs {len(items)}/{unconverted} walked"
            )

        retry(check)


def test_budgets_on_staging(fetch: Fetch, api_token: str) -> None:
    from django.utils import timezone

    from insights.api.serializers import BudgetsSerializer
    from insights.selectors import budget_report

    today = timezone.localdate()
    month = today.replace(day=1)
    with (
        synthetic_category("Acceptance Budgeted") as budgeted,
        synthetic_category("Acceptance Unbudgeted") as unbudgeted,
        synthetic_account("Insight Budgets") as account,
        monthly_budget(budgeted, month, 10000),
    ):
        add_transaction(
            account, amount=-2500, day=today, merchant="Acceptance Shop", category=budgeted
        )
        add_transaction(
            account, amount=-700, day=today, merchant="Acceptance Shop", category=unbudgeted
        )

        def check() -> None:
            now = timezone.localdate()  # the server reads it on every request
            want = wire(BudgetsSerializer(budget_report(month, today=now)))
            body = read(fetch, api_token, f"/api/v1/budgets?month={month:%Y-%m}")
            assert body == want
            lines = {line["category"]["id"]: line for line in body["lines"]}
            line = lines[budgeted.id]
            assert (line["limit"], line["spent"]) == (money(10000), money(2500))
            assert (line["percent"], line["status"]) == (25, "ok")
            line = lines[unbudgeted.id]
            assert (line["limit"], line["spent"]) == (None, money(700))
            assert (line["percent"], line["status"]) == (None, "unbudgeted")

        retry(check)


def test_net_worth_on_staging(fetch: Fetch, api_token: str) -> None:
    from django.utils import timezone

    from connections.models import Account
    from insights.api.serializers import NetWorthSerializer
    from insights.selectors import net_worth, net_worth_report
    from ledger.services.snapshots import write_snapshot

    today = timezone.localdate()
    snapshot_day = today - dt.timedelta(days=3)
    with synthetic_account("Insight Net Worth", connector_type="file") as account:
        write_snapshot(account, snapshot_day, 123400, account.currency)

        def check() -> None:
            now = timezone.localdate()  # the server reads it on every request
            want = wire(NetWorthSerializer(net_worth_report("1m", now)))
            body = read(fetch, api_token, "/api/v1/net-worth?range=1m")
            assert body == want
            # Everything else on staging is the baseline; our account is the difference.
            others = list(Account.objects.exclude(id=account.id).values_list("id", flat=True))
            baseline = {
                d.day.isoformat(): d.total
                for d in net_worth(now - dt.timedelta(days=30), now, account_ids=others)
            }
            points = {p["day"]: p["total"]["amount"] for p in body["series"]}
            for day, total in points.items():
                ours = 123400 if day >= snapshot_day.isoformat() else 0
                assert day in baseline, f"{day} is in the API series but not the baseline"
                assert total - baseline[day] == ours, f"{day}: ours came to {total - baseline[day]}"
            assert snapshot_day.isoformat() in points, "the snapshot day is missing"

        retry(check)


def test_debts_on_staging(fetch: Fetch, api_token: str) -> None:
    from django.utils import timezone

    from insights.api.serializers import DebtSerializer
    from insights.domain.debt import month_ends
    from insights.selectors import debts
    from ledger.services.snapshots import write_snapshot

    today = timezone.localdate()
    promo_ends_on = today + dt.timedelta(days=30)
    with synthetic_account("Insight Debts", kind="card", connector_type="file") as card:
        ends = month_ends(today)
        # 90000 paid down a month for three months: ends[0] predates the first snapshot.
        for day, owed in ((ends[1], 300000), (ends[2], 270000), (ends[3], 240000), (today, 210000)):
            write_snapshot(card, day, -owed, card.currency)
        add_debt_terms(card, apr="24.900", promo_apr="0", promo_ends_on=promo_ends_on)

        def check() -> None:
            want = wire(DebtSerializer(debts(timezone.localdate()), many=True))
            body = read(fetch, api_token, "/api/v1/debts")
            assert body == want
            line = next((d for d in body if d["account_id"] == card.id), None)
            assert line is not None, "the card is missing from /debts"
            assert line["name"] == card.name
            assert line["owed"] == money(210000)
            assert line["monthly_payment"] == money(30000)
            assert line["terms"]["apr"] == "24.900"
            assert line["terms"]["promo_apr"] == "0.000"
            assert line["terms"]["promo_ends_on"] == promo_ends_on.isoformat()
            assert line["projection"]["payoff_on"] is not None
            assert line["promo_warning"] is True

        retry(check)


def test_subscriptions_on_staging(fetch: Fetch, api_token: str) -> None:
    from django.utils import timezone

    from insights.api.serializers import SubscriptionSerializer
    from insights.models import Subscription
    from insights.selectors import subscriptions_list

    today = timezone.localdate()
    with (
        synthetic_account("Insight Subscriptions") as account,
        synthetic_subscription(
            account,
            interval_days=14,
            typical_amount=1500,
            status=Subscription.Status.ACTIVE,
            last_seen=today,
        ) as subscription,
    ):

        def check() -> None:
            want = wire(SubscriptionSerializer(subscriptions_list(), many=True))
            body = read(fetch, api_token, "/api/v1/subscriptions")
            assert body == want
            line = next((s for s in body if s["id"] == subscription.id), None)
            assert line is not None, "the subscription is missing from /subscriptions"
            assert line["merchant"] == subscription.merchant
            assert line["interval_days"] == 14
            assert line["typical"] == money(1500)
            # 1500 * 30 // 14, rounded down.
            assert line["monthly_equivalent"] == money(3214)
            assert (line["status"], line["last_seen"]) == ("active", today.isoformat())
            assert line["price_rise_pending"] is False

        retry(check)


def test_trips_on_staging(fetch: Fetch, api_token: str) -> None:
    from django.utils import timezone

    from ledger.api.serializers import TripSerializer
    from ledger.selectors import trips

    today = timezone.localdate()
    start, end = today - dt.timedelta(days=10), today - dt.timedelta(days=9)
    with (
        synthetic_account("Insight Trips") as account,
        synthetic_trip(start=start, end=end, countries=["JP"]) as trip,
    ):
        for day, amount in ((start, -1000), (end, -2500)):
            add_transaction(
                account, amount=amount, day=day, merchant="Acceptance Trip Shop", trip=trip
            )

        def check() -> None:
            want = wire(TripSerializer(trips(), many=True))
            body = read(fetch, api_token, "/api/v1/trips")
            assert body == want
            line = next((t for t in body if t["id"] == trip.id), None)
            assert line is not None, "the trip is missing from /trips"
            assert line["name"] == trip.name
            assert (line["start"], line["end"]) == (start.isoformat(), end.isoformat())
            assert line["countries"] == ["JP"]
            assert line["spend"] == money(3500)
            assert line["unconverted"] == 0

        retry(check)
