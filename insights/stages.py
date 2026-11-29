"""Insights stage wrappers: valuations, subscriptions and alerts, plus the daily reminder task."""

from django.utils import timezone

from connections.models import Account
from insights.services.alerts import queue_alerts, queue_digests, queue_promo_warnings
from insights.services.subscriptions import refresh_subscriptions
from insights.services.valuations import queue_valuation_reminders, snapshot_valuations
from ledger.pipeline import StageContext, StageResult


class ValuationsStage:
    """Turn manual valuations into balance snapshots, for the named connections or all."""

    name = "valuations"

    def run(self, ctx: StageContext) -> StageResult:
        account_ids = None
        if ctx.connection_ids:
            account_ids = list(
                Account.objects.filter(connection_id__in=ctx.connection_ids).values_list(
                    "pk", flat=True
                )
            )
        return StageResult(self.name, True, snapshot_valuations(account_ids))


class ValuationRemindersTask:
    """Daily: nudge for any manual account still without this month's valuation."""

    name = "valuation_reminders"

    def run(self, ctx: StageContext) -> StageResult:
        queued = queue_valuation_reminders(today=timezone.localdate())
        return StageResult(self.name, True, {"reminders_queued": queued})


class SubscriptionsStage:
    """Detect recurring charges and keep the subscription list current (spec S4.6)."""

    name = "subscriptions"

    def run(self, ctx: StageContext) -> StageResult:
        return refresh_subscriptions(ctx, today=timezone.localdate())


class AlertsStage:
    """Queue budget-threshold and large-transaction notifications (spec S4.8)."""

    name = "alerts"

    def run(self, ctx: StageContext) -> StageResult:
        return StageResult(self.name, True, queue_alerts(ctx, now=timezone.now()))


class PromoWarningsTask:
    """Daily: warn when a card's promo rate is about to end (spec S4.10)."""

    name = "promo_warnings"

    def run(self, ctx: StageContext) -> StageResult:
        account_ids = None
        if ctx.connection_ids:
            account_ids = list(
                Account.objects.filter(connection_id__in=ctx.connection_ids).values_list(
                    "pk", flat=True
                )
            )
        queued = queue_promo_warnings(timezone.localdate(), account_ids=account_ids)
        return StageResult(self.name, True, {"warnings_queued": queued})


class DigestsTask:
    """Daily: queue the Sunday digest and the month-end recap when today is their day."""

    name = "digests"

    def run(self, ctx: StageContext) -> StageResult:
        return StageResult(self.name, True, queue_digests(timezone.localdate()))
