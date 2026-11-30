"""Keep `Subscription` rows in step with the recurring series the detector finds (spec S4.6).

Counts only in the result; nothing here logs merchants or amounts.
"""

from collections import defaultdict
from datetime import date, timedelta

from django.core.exceptions import ValidationError
from django.db import transaction

from insights.domain.subscriptions import Charge, Series, detect, is_ended, is_overdue
from insights.models import Subscription
from ledger.domain.rules import fold
from ledger.models import FlowKind, Transaction
from ledger.pipeline import StageContext, StageResult

NAME = "subscriptions"
LOOKBACK_DAYS = 400

Group = tuple[str, str]  # (folded merchant, currency)


class _Row:
    __slots__ = ("account_id", "amount", "day", "id")

    def __init__(self, id: int, account_id: int, day: date, amount: int) -> None:
        self.id, self.account_id, self.day, self.amount = id, account_id, day, amount


def _in_scope(ctx: StageContext, connection_id: int, day: date) -> bool:
    if ctx.connection_ids and connection_id not in ctx.connection_ids:
        return False
    if ctx.since is not None and day < ctx.since:
        return False
    return ctx.until is None or day <= ctx.until


def _newest_account(series: Series, rows: list[_Row]) -> int:
    last = series.charges[-1]
    same_day = [r for r in rows if r.day == last.day and r.amount == last.amount]
    return max(same_day, key=lambda r: r.id).account_id


def _apply(sub: Subscription, **values: object) -> bool:
    changed = False
    for field, value in values.items():
        if getattr(sub, field) != value:
            setattr(sub, field, value)
            changed = True
    return changed


def refresh_subscriptions(ctx: StageContext, *, today: date) -> StageResult:
    unbounded = not (ctx.connection_ids or ctx.since or ctx.until)
    rows = Transaction.objects.filter(
        status=Transaction.Status.BOOKED,
        flow_kind=FlowKind.SPEND,
        amount__lt=0,
        booked_on__gte=today - timedelta(days=LOOKBACK_DAYS),
        booked_on__lte=today,
    ).exclude(merchant="")
    groups: dict[Group, list[_Row]] = defaultdict(list)
    scoped: set[Group] = set()
    for pk, account_id, connection_id, day, amount, currency, merchant in rows.values_list(
        "id",
        "account_id",
        "account__connection_id",
        "booked_on",
        "amount",
        "currency",
        "merchant",
    ):
        key = (fold(merchant), currency)
        groups[key].append(_Row(pk, account_id, day, -amount))
        if unbounded or _in_scope(ctx, connection_id, day):
            scoped.add(key)

    counts = {"series": 0, "created": 0, "updated": 0, "price_rises": 0, "ended": 0, "revived": 0}
    with transaction.atomic():
        for key in sorted(scoped):
            merchant, currency = key
            group = groups[key]
            found = detect(
                merchant, currency, [Charge(r.day, r.amount) for r in group], today=today
            )
            counts["series"] += len(found)
            for series in found:
                _upsert(series, group, today, counts)
        _end_overdue(scoped if not unbounded else None, today, counts)
    return StageResult(NAME, True, counts)


def _upsert(series: Series, group: list[_Row], today: date, counts: dict[str, int]) -> None:
    account_id = _newest_account(series, group)
    first = series.charges[0].day
    sub = (
        Subscription.objects.select_for_update()
        .filter(
            merchant=series.merchant, interval_days=series.interval_days, currency=series.currency
        )
        .first()
    )
    if sub is None:
        if is_ended(series, today):
            return
        Subscription.objects.create(
            merchant=series.merchant,
            interval_days=series.interval_days,
            currency=series.currency,
            status=Subscription.Status.NEW,
            typical_amount=series.typical_amount,
            last_seen=series.last_seen,
            first_seen=first,
            account_id=account_id,
        )
        counts["created"] += 1
        return
    if sub.status == Subscription.Status.DISMISSED:
        return
    if sub.status == Subscription.Status.ENDED:
        if series.last_seen > sub.last_seen and not is_ended(series, today):
            sub.status = Subscription.Status.NEW
            sub.typical_amount = series.typical_amount
            sub.last_seen = series.last_seen
            sub.account_id = account_id
            sub.first_seen = first
            sub.price_rise_pending = False
            sub.previous_amount = None
            sub.price_rise_on = None
            sub.save()
            counts["revived"] += 1
        return
    changed = _apply(
        sub,
        typical_amount=series.typical_amount,
        last_seen=series.last_seen,
        account_id=account_id,
        first_seen=min(sub.first_seen, first) if sub.first_seen else first,
    )
    if series.price_rise and not _already_recorded(sub, series.price_rise[0], series.last_seen):
        rise = {"previous_amount": series.price_rise[0], "price_rise_on": series.last_seen}
        if sub.status == Subscription.Status.ACTIVE:
            _apply(sub, price_rise_pending=True, **rise)
            counts["price_rises"] += 1
            changed = True
        else:
            # A new series is already in the inbox. Record the rise without flagging it,
            # so confirming the series later does not raise it a second time.
            changed = _apply(sub, **rise) or changed
    if changed:
        sub.save()
        counts["updated"] += 1


def _already_recorded(sub: Subscription, baseline: int, on: date) -> bool:
    """True when this rise, from this baseline, was flagged or recorded before.

    The baseline is the median of the charges before the newest, so the second charge at
    a new price still looks like a rise from the old one. Comparing baselines stops one
    rise being flagged twice, while a later rise from the new price is still caught.
    """
    if sub.price_rise_on is None:
        return False
    return sub.price_rise_on == on or sub.previous_amount == baseline


def _end_overdue(scope: set[Group] | None, today: date, counts: dict[str, int]) -> None:
    live = Subscription.objects.select_for_update().filter(
        status__in=[Subscription.Status.NEW, Subscription.Status.ACTIVE]
    )
    for sub in live:
        if scope is not None and (sub.merchant, sub.currency) not in scope:
            continue
        if is_overdue(sub.last_seen, sub.interval_days, today):
            sub.status = Subscription.Status.ENDED
            sub.save()
            counts["ended"] += 1


def set_status(subscription_id: int, status: str) -> Subscription:
    """Dismiss a subscription, or bring a dismissed one back to active."""
    if status not in (Subscription.Status.DISMISSED, Subscription.Status.ACTIVE):
        raise ValidationError({"status": "Must be dismissed or active."})
    with transaction.atomic():
        sub = Subscription.objects.select_for_update().get(id=subscription_id)
        if sub.status != status:
            sub.status = status
            sub.save(update_fields=["status"])
    return sub


def dismiss(subscription_id: int) -> Subscription:
    return set_status(subscription_id, Subscription.Status.DISMISSED)
