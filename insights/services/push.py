"""Send queued notifications through APNs, at most once each (spec M5 section 4.3).

`notify` can't read categories, accounts or transactions, so this use case lives here: it
claims rows, resolves the names and figures each push needs, renders it and sends it to
every active device. Logs carry ids, types, statuses, codes and counts. Never a device
token, a title, a body or any figure from a payload.
"""

import logging
from collections.abc import Callable, Collection, Mapping
from datetime import date, datetime
from typing import Literal, Protocol

from django.conf import settings
from django.utils import timezone

from connections.models import Account
from connections.secrets import get_secret_store
from insights.models import DebtTerms, Subscription
from insights.selectors import totals_between
from insights.services.alerts import PROMO_ACCOUNT_TYPES
from ledger.models import Category, Transaction
from notify import services
from notify.apns import ApnsClient, ApnsResult, apns_enabled, build_http
from notify.domain.apns import Outcome, Push, collapse_id
from notify.domain.messages import render
from notify.models import Device, Notification

log = logging.getLogger(__name__)

Type = Notification.Type
COUNTS = (
    "sent",
    "retry",
    "failed",
    "skipped",
    "superseded",
    "devices_dropped",
    "config_error",
    "disabled",
    "out_of_time",
)
OUT_OF_TIME = "out_of_time"
_PERIODS = {7: "week", 30: "month", 91: "quarter", 365: "year"}


class Sender(Protocol):
    """What `deliver` needs from a client: `ApnsClient`, or a fake in tests."""

    def send(self, token: str, environment: str, push: Push, now: datetime) -> ApnsResult: ...


def period_name(interval_days: int) -> str:
    return _PERIODS.get(interval_days, f"{interval_days} days")


class Skip(Exception):
    """The row no longer makes sense to send. `code` goes in its `last_error`."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def resolve_facts(n: Notification, today: date) -> Mapping[str, object]:
    """The payload plus the names and figures `render` needs (see `notify.domain.messages`).

    `today` is the local date at send time. Raises `Skip` for a row that went out of date
    after it was queued, and anything else if an object the payload points at is gone."""
    facts: dict[str, object] = dict(n.payload)
    p = n.payload
    match n.type:
        case Type.BUDGET_THRESHOLD:
            facts["category"] = Category.objects.get(pk=p["category_id"]).name
        case Type.LARGE_TRANSACTION:
            txn = Transaction.objects.select_related("category").get(pk=p["transaction_id"])
            # The alert fired on the reporting amount, so show that one when there is one.
            if txn.reporting_currency:
                facts["amount"], facts["currency"] = txn.amount_reporting, txn.reporting_currency
            else:
                facts["amount"], facts["currency"] = txn.amount, txn.currency
            facts["category"] = txn.category.name if txn.category else None
        case Type.WEEKLY_DIGEST:
            end = date.fromisoformat(p["end"])
            facts["month_spend"] = totals_between(end.replace(day=1), end).spend
            facts["month_name"] = f"{end:%B}"
        case Type.SUBSCRIPTION_NEW | Type.SUBSCRIPTION_PRICE:
            sub = Subscription.objects.get(pk=p["subscription_id"])
            facts["amount"], facts["currency"] = sub.typical_amount, sub.currency
            facts["period"] = period_name(sub.interval_days)
        case Type.PROMO_ENDING:
            # The same filter `queue_promo_warnings` uses: no warning for a closed account.
            account = Account.objects.filter(
                pk=p["account_id"], is_active=True, type__in=PROMO_ACCOUNT_TYPES
            ).first()
            if account is None:
                raise Skip("account_gone")
            ends = date.fromisoformat(p["promo_ends_on"])
            terms = DebtTerms.objects.filter(account=account).first()
            # A moved date queues a fresh warning under its own dedupe key, so this one is stale.
            if terms is None or terms.promo_ends_on != ends:
                raise Skip("promo_changed")
            if terms.promo_apr is None:
                raise Skip("promo_unknown")
            if today > ends:
                raise Skip("promo_ended")
            facts["account_type"] = account.get_type_display()
            facts["promo_apr"] = terms.promo_apr
            facts["days_left"] = (ends - today).days
    return facts


def render_push(n: Notification, today: date) -> Push:
    message = render(n.type, resolve_facts(n, today))
    kind: Literal["alert", "background"] = (
        "background" if n.type == Type.WIDGET_REFRESH else "alert"
    )
    return Push(kind, message.title, message.body, message.link, collapse_id(n.dedupe_key))


def deliver(
    now: datetime,
    *,
    client: Sender | None = None,
    notification_ids: Collection[int] | None = None,
    device_ids: Collection[int] | None = None,
    clock: Callable[[], datetime] = timezone.now,
) -> dict[str, int]:
    """Claim due rows and send each to every active device. Returns counts by outcome.

    Scheduled runs pass neither id set. Acceptance tests pass both, so a synthetic row
    reaches only a synthetic device and real pending rows are never touched. `clock` is
    checked against the run's time budget; a test that passes a fixed `now` passes a
    clock that agrees with it."""
    if not apns_enabled():
        log.warning("push delivery off: APNs key id, team id or topic not set")
        return {"disabled": 1}
    if client is not None:
        return _deliver(now, client, notification_ids, device_ids, clock=clock)
    key = get_secret_store().read(settings.APNS_KEY_SECRET_REF)
    http = build_http()
    try:
        built = ApnsClient(
            key, settings.APNS_KEY_ID, settings.APNS_TEAM_ID, settings.APNS_TOPIC, http
        )
        try:
            built.check(now)
        except Exception as exc:
            # A key that can't sign would fail the first send of every run, and that row
            # would be lost to failed/unknown. Stop before claiming anything. The error's
            # text could quote the key, so log only its class.
            log.error("push delivery off: APNs key can't sign error=%s", type(exc).__name__)
            return {"config_error": 1}
        return _deliver(now, built, notification_ids, device_ids, clock=clock)
    finally:
        http.close()


def _deliver(
    now: datetime,
    client: Sender,
    notification_ids: Collection[int] | None,
    device_ids: Collection[int] | None,
    *,
    clock: Callable[[], datetime] = timezone.now,
) -> dict[str, int]:
    """Send the claimed rows until they run out or the run's time budget does.

    The claim stamps `claimed_at=now`, so the budget counts from `now`. `clock` reads the
    time before each row and before each device; tests pass a fake one."""
    deadline = now + services.RUN_BUDGET
    counts = dict.fromkeys(COUNTS, 0)
    claimed = services.claim_pending(now, notification_ids=notification_ids)
    active = Device.objects.filter(is_active=True).order_by("pk")
    if device_ids is not None:
        active = active.filter(pk__in=device_ids)
    devices = list(active)

    for index, n in enumerate(claimed):
        if n.status != Notification.Status.SENDING:
            counts["superseded"] += 1
            continue
        if clock() >= deadline:
            _out_of_time(claimed[index:], counts)
            break
        try:
            stop = _send_one(now, client, n, devices, counts, lambda: clock() >= deadline)
        except BaseException:
            # Something unexpected, such as a key that can't sign. The row in flight may
            # have gone out, so it stays `sending` and later turns failed/unknown. The rows
            # behind it were never tried, so they go back without costing an attempt.
            log.error("push delivery aborted at id=%d", n.pk)
            _put_back(claimed[index + 1 :], "aborted")
            raise
        if stop == OUT_OF_TIME:
            _out_of_time(claimed[index + 1 :], counts)
            break
        if stop:
            _put_back(claimed[index + 1 :], stop)
            break

    _log_counts(counts)
    return counts


def _out_of_time(rest: list[Notification], counts: dict[str, int]) -> None:
    # Rows left `sending` would turn failed/unknown at the next run's claim. These were
    # never tried, so they go back without costing an attempt.
    counts["superseded"] += sum(r.status != Notification.Status.SENDING for r in rest)
    counts["out_of_time"] += _put_back(rest, OUT_OF_TIME)
    log.warning("push delivery out of time; put back=%d", counts["out_of_time"])


def _put_back(rows: Collection[Notification], code: str) -> int:
    """Return untried rows to pending without costing an attempt. Returns how many."""
    return sum(
        services.mark_config_error(rest, code)
        for rest in rows
        if rest.status == Notification.Status.SENDING
    )


def _send_one(
    now: datetime,
    client: Sender,
    n: Notification,
    devices: list[Device],
    counts: dict[str, int],
    out_of_time: Callable[[], bool],
) -> str:
    """Send one row to every device it hasn't reached yet and record its outcome.

    Returns OUT_OF_TIME when the run's budget ran out between devices, or the code of a
    config error; either one must stop the batch. Else an empty string."""
    reached = set(n.sent_to)
    try:
        push = render_push(n, timezone.localdate(now))
    except Exception as exc:
        if reached:
            # A phone already has it, so it went out whatever it says now.
            counts["sent"] += services.mark_sent(n, now=now)
        elif isinstance(exc, Skip):
            log.info("push skipped id=%d type=%s code=%s", n.pk, n.type, exc.code)
            counts["skipped"] += services.mark_skipped(n, exc.code)
        else:
            # The exception's text can quote a payload figure, so log only its class.
            log.error("push render failed id=%d type=%s error=%s", n.pk, n.type, type(exc).__name__)
            counts["failed"] += services.mark_failed(n, "render_error")
        return ""

    retry_code = ""
    for device in [d for d in devices if d.pk not in reached]:
        if out_of_time():
            # The devices not reached get it from the next run; the ones reached never again.
            counts["out_of_time"] += services.mark_partly_sent(n, reached, OUT_OF_TIME)
            return OUT_OF_TIME
        result = client.send(device.apns_token, device.environment, push, now)
        if result.outcome == Outcome.CONFIG_ERROR:
            log.error(
                "APNs refused our credentials or request; stopping status=%d reason=%s",
                result.status,
                result.reason,
            )
            code = result.reason or str(result.status)
            if reached:
                # The next run sends it only to the devices not reached; those never again.
                services.mark_partly_sent(n, reached, code)
            else:
                services.mark_config_error(n, code)
            counts["config_error"] += 1
            return code
        if result.outcome == Outcome.DROP_DEVICE:
            services.deactivate_device(device)
            devices.remove(device)
            counts["devices_dropped"] += 1
            log.info("push device dropped device=%d status=%d", device.pk, result.status)
        elif result.outcome == Outcome.RETRY:
            retry_code = retry_code or result.reason or "retries"
        else:
            reached.add(device.pk)

    if reached:
        counts["sent"] += services.mark_sent(n, now=now)
    elif retry_code:
        # Count only what was recorded: a later run may have marked the row failed/unknown.
        status = services.mark_retry(n, retry_code)
        if status == Notification.Status.FAILED:
            counts["failed"] += 1
        elif status == Notification.Status.PENDING:
            counts["retry"] += 1
    else:
        counts["skipped"] += services.mark_skipped(n, "no_device")
    log.debug("push id=%d type=%s status=%s", n.pk, n.type, n.status)
    return ""


def _log_counts(counts: Mapping[str, int]) -> None:
    log.info("push delivery %s", {k: v for k, v in counts.items() if v})
