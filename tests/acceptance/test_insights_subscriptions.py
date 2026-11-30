"""A repeating charge becomes a subscription, a price rise is flagged, and confirming the rise
accepts the new charge's size, on the deployed stack."""

import datetime as dt
import uuid

import pytest
from django.db.backends.base.base import BaseDatabaseWrapper

from tests.acceptance.conftest import Fetch
from tests.acceptance.insights_data import (
    ensure_current_rate,
    foreign_currency,
    in_reporting,
    synthetic_account,
    synthetic_subscription,
)
from tests.acceptance.test_api_insights import read, retry


def test_subscription_detected_on_staging(db_connection: BaseDatabaseWrapper) -> None:
    from django.conf import settings
    from django.utils import timezone

    from connections.models import Account, Connection, Institution
    from insights.models import Subscription
    from insights.services.review import resolve
    from insights.stages import SubscriptionsStage
    from ledger.domain.rules import fold
    from ledger.models import FlowKind, Transaction
    from ledger.pipeline import StageContext
    from ledger.stages import FlowKindStage

    name = f"Acceptance Subscriptions {uuid.uuid4().hex[:12]}"
    merchant = f"Acceptance Sub {uuid.uuid4().hex[:12]}"
    folded = fold(merchant)
    currency = settings.REPORTING_CURRENCY
    institution = Institution.objects.create(name=name, country="", connector_type="manual")
    try:
        connection = Connection.objects.create(
            institution=institution, status=Connection.Status.ACTIVE
        )
        account = Account.objects.create(
            connection=connection,
            external_id="acceptance-subscriptions",
            name="Synthetic current account",
            type="current",
            currency=currency,
        )
        yesterday = timezone.localdate() - dt.timedelta(days=1)

        def charge(
            day: dt.date,
            amount: int,
            *,
            merchant: str = merchant,
            currency: str = currency,
            flow_kind: str = "",
            status: str = Transaction.Status.BOOKED,
        ) -> None:
            Transaction.objects.create(
                account=account,
                dedupe_hash=uuid.uuid4().hex,
                booked_on=day,
                amount=amount,
                currency=currency,
                merchant=merchant,
                status=status,
                flow_kind=flow_kind,
            )

        # The detector ignores charges after today, so the fifth charge can't sit 30 days
        # after "yesterday". Four charges end 30 days before yesterday; the fifth is yesterday.
        for days_back in (120, 90, 60, 30):
            charge(yesterday - dt.timedelta(days=days_back), -999)

        ctx = StageContext(connection_ids=(connection.id,))

        def run_stages() -> None:
            for stage in (FlowKindStage(), SubscriptionsStage()):
                result = stage.run(ctx)
                assert result.ok, f"the {result.name} stage failed"

        run_stages()
        kinds = set(Transaction.objects.filter(account=account).values_list("flow_kind", flat=True))
        assert kinds == {FlowKind.SPEND}, f"rows were classified as {kinds}"

        found = list(Subscription.objects.filter(merchant=folded, currency=currency))
        assert len(found) == 1, f"expected one series, found {len(found)}"
        sub = found[0]
        assert sub.status == Subscription.Status.NEW
        assert sub.interval_days == 30
        assert sub.typical_amount == 999
        assert sub.last_seen == yesterday - dt.timedelta(days=30)
        assert sub.price_rise_pending is False

        sub.status = Subscription.Status.ACTIVE
        sub.save()
        charge(yesterday, -1079)
        run_stages()

        sub.refresh_from_db()
        assert Subscription.objects.filter(merchant=folded, currency=currency).count() == 1
        assert sub.price_rise_pending is True, "the +8% charge was not flagged as a price rise"
        assert sub.previous_amount == 999
        assert sub.price_rise_on == yesterday
        assert sub.last_seen == yesterday

        # Rows the new charge's size must not come from, each larger than the real one so
        # picking any of them would show: another merchant, the day before, money in, a
        # transfer, a pending row and another currency. They go in after detection so the
        # series itself is unchanged.
        other_currency = "EUR" if currency != "EUR" else "USD"
        spend = FlowKind.SPEND
        charge(yesterday, -9000, merchant=f"{merchant} Other", flow_kind=spend)
        charge(yesterday - dt.timedelta(days=1), -8000, flow_kind=spend)
        charge(yesterday, 7000, flow_kind=FlowKind.REFUND)
        charge(yesterday, -6000, flow_kind=FlowKind.TRANSFER)
        charge(yesterday, -5000, flow_kind=spend, status=Transaction.Status.PENDING)
        charge(yesterday, -4000, flow_kind=spend, currency=other_currency)

        resolve(f"sub:{sub.id}", "confirm")

        sub.refresh_from_db()
        assert sub.typical_amount == 1079, "confirming the rise did not accept the new charge"
        assert sub.price_rise_pending is False
        assert sub.status == Subscription.Status.ACTIVE
    finally:
        Subscription.objects.filter(merchant=folded).delete()
        Transaction.objects.filter(account__connection__institution=institution).delete()
        Account.objects.filter(connection__institution=institution).delete()
        Connection.objects.filter(institution=institution).delete()
        institution.delete()


@pytest.mark.usefixtures("sync_lock")
def test_foreign_subscription_in_reporting_currency_on_staging(
    fetch: Fetch, api_token: str
) -> None:
    from django.utils import timezone

    from insights.models import Subscription

    currency = foreign_currency()
    ensure_current_rate(currency)
    with (
        synthetic_account("Foreign Subscription", currency=currency) as account,
        synthetic_subscription(
            account,
            interval_days=14,
            typical_amount=1250,
            status=Subscription.Status.ACTIVE,
            last_seen=timezone.localdate(),
        ) as subscription,
    ):

        def check() -> None:
            body = read(fetch, api_token, "/api/v1/subscriptions")
            line = next((s for s in body if s["id"] == subscription.id), None)
            assert line is not None, "the subscription is missing from /subscriptions"
            assert line["typical"] == {"amount": 1250, "currency": currency}
            assert line["typical_reporting"] == in_reporting(1250, currency)
            # 1250 * 30 // 14, then converted once.
            assert line["monthly_equivalent"] == {"amount": 2678, "currency": currency}
            assert line["monthly_equivalent_reporting"] == in_reporting(2678, currency)
            assert line["unconverted"] == 0

        retry(check)
