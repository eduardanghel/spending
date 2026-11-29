"""A repeating charge becomes a subscription, and a price rise is flagged, on the deployed stack."""

import datetime as dt
import uuid

from django.db.backends.base.base import BaseDatabaseWrapper


def test_subscription_detected_on_staging(db_connection: BaseDatabaseWrapper) -> None:
    from django.conf import settings
    from django.utils import timezone

    from connections.models import Account, Connection, Institution
    from insights.models import Subscription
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

        def charge(day: dt.date, amount: int) -> None:
            Transaction.objects.create(
                account=account,
                dedupe_hash=uuid.uuid4().hex,
                booked_on=day,
                amount=amount,
                currency=currency,
                merchant=merchant,
                status=Transaction.Status.BOOKED,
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
    finally:
        Subscription.objects.filter(merchant=folded).delete()
        Transaction.objects.filter(account__connection__institution=institution).delete()
        Account.objects.filter(connection__institution=institution).delete()
        Connection.objects.filter(institution=institution).delete()
        institution.delete()
