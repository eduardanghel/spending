"""Delivering queued pushes through APNs at most once (spec M5 section 4.3)."""

import logging
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from itertools import count
from typing import Any
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest
from django.utils import timezone

from connections.models import Account
from insights.models import DebtTerms, Subscription
from insights.services import push
from insights.services.alerts import queue_promo_warnings
from insights.services.push import deliver, resolve_facts
from ledger.models import FlowKind
from notify.domain.apns import collapse_id
from notify.models import Device, Notification
from notify.services import RUN_BUDGET, STUCK_AFTER
from tests.factories import (
    AccountFactory,
    CategoryFactory,
    DebtTermsFactory,
    TransactionFactory,
)
from tests.fakes.apns import FakeApnsClient

pytestmark = pytest.mark.django_db

Status = Notification.Status
_seq = count()

TOKEN_A = "a1" * 32
TOKEN_B = "b2" * 32
TOKEN_C = "c3" * 32
TODAY = date(2026, 12, 1)
LONDON = ZoneInfo("Europe/London")


@pytest.fixture(autouse=True)
def _apns_on(settings: Any) -> None:
    settings.APNS_KEY_ID = "KEYID12345"
    settings.APNS_TEAM_ID = "TEAMID1234"
    settings.APNS_TOPIC = "app.example.spending"
    settings.REPORTING_CURRENCY = "GBP"


def _device(token: str, **fields: Any) -> Device:
    return Device.objects.create(apns_token=token, **fields)


def _row(
    type: str = Notification.Type.PENSION_REMINDER,
    payload: dict[str, Any] | None = None,
    *,
    age: timedelta = timedelta(minutes=1),
    **fields: Any,
) -> Notification:
    if payload is None:
        payload = {"account_id": 1, "month": "2026-11"}
    n = Notification.objects.create(
        type=type, payload=payload, dedupe_key=f"push-test:{next(_seq)}", **fields
    )
    Notification.objects.filter(pk=n.pk).update(created_at=timezone.now() - age)
    n.refresh_from_db()
    return n


def _budget(threshold: int, category_id: int, month: str = "2026-11") -> Notification:
    return _row(
        Notification.Type.BUDGET_THRESHOLD,
        {
            "category_id": category_id,
            "month": month,
            "threshold": threshold,
            "spent": 24000 if threshold == 80 else 31000,
            "limit": 30000,
            "currency": "GBP",
        },
    )


def _state(n: Notification) -> tuple[str, int, str]:
    n.refresh_from_db()
    return n.status, n.attempts, n.last_error


def _counts(**nonzero: int) -> dict[str, int]:
    base = dict.fromkeys(
        (
            "sent",
            "retry",
            "failed",
            "skipped",
            "superseded",
            "devices_dropped",
            "config_error",
            "disabled",
            "out_of_time",
        ),
        0,
    )
    return base | nonzero


def test_sends_to_every_active_device_and_marks_sent() -> None:
    _device(TOKEN_A)
    _device(TOKEN_B, environment=Device.Environment.SANDBOX)
    _device(TOKEN_C, is_active=False)
    n = _row()
    client = FakeApnsClient()
    now = timezone.now()

    assert deliver(now, client=client) == _counts(sent=1)

    assert [(s.token, s.environment) for s in client.sent] == [
        (TOKEN_A, "production"),
        (TOKEN_B, "sandbox"),
    ]
    sent = client.sent[0].push
    assert (sent.kind, sent.title, sent.link) == (
        "alert",
        "Pension balance due",
        "spending://wealth",
    )
    assert sent.collapse_id == collapse_id(n.dedupe_key)
    n.refresh_from_db()
    assert n.status == Status.SENT
    assert n.sent_at is not None


def test_rows_older_than_48h_are_skipped_not_sent() -> None:
    _device(TOKEN_A)
    old = _row(age=timedelta(hours=48, minutes=1))
    client = FakeApnsClient()
    deliver(timezone.now(), client=client)
    assert client.sent == []
    assert _state(old) == (Status.SKIPPED, 0, "stale")


def test_stale_row_a_phone_has_is_sent_and_goes_to_no_more_devices() -> None:
    a = _device(TOKEN_A)
    _device(TOKEN_B)
    old = _row(age=timedelta(hours=48, minutes=1), sent_to=[a.pk])
    client = FakeApnsClient()
    assert deliver(timezone.now(), client=client) == _counts()
    assert client.sent == []
    assert _state(old) == (Status.SENT, 0, "stale")
    assert old.sent_to == [a.pk]


def test_stuck_sending_row_becomes_failed_unknown() -> None:
    _device(TOKEN_A)
    now = timezone.now()
    stuck = _row(status=Status.SENDING, claimed_at=now - timedelta(minutes=10, seconds=1))
    client = FakeApnsClient()
    deliver(now, client=client)
    # It may already have gone out before the crash, so it is never sent again.
    assert client.sent == []
    assert _state(stuck) == (Status.FAILED, 0, "unknown")


def test_80_and_100_in_one_claim_send_only_100() -> None:
    _device(TOKEN_A)
    food = CategoryFactory.create(name="Synthetic dining")
    eighty = _budget(80, food.pk)
    hundred = _budget(100, food.pk)
    client = FakeApnsClient()

    assert deliver(timezone.now(), client=client) == _counts(sent=1, superseded=1)

    assert [s.push.title for s in client.sent] == ["Synthetic dining: 100% of budget"]
    assert client.sent[0].push.body == "310.00 GBP of 300.00 GBP this month"
    assert client.sent[0].push.link == "spending://budgets?month=2026-11"
    assert _state(eighty) == (Status.SKIPPED, 0, "superseded")
    assert _state(hundred)[0] == Status.SENT


def test_superseded_80_a_phone_has_is_sent_and_goes_to_no_more_devices() -> None:
    a = _device(TOKEN_A)
    _device(TOKEN_B)
    food = CategoryFactory.create(name="Synthetic dining")
    eighty = _budget(80, food.pk)
    Notification.objects.filter(pk=eighty.pk).update(sent_to=[a.pk])
    hundred = _budget(100, food.pk)
    client = FakeApnsClient()

    assert deliver(timezone.now(), client=client) == _counts(sent=1, superseded=1)

    # Only the 100% goes out, to both phones; B never gets the 80%.
    assert [(s.token, s.push.title) for s in client.sent] == [
        (TOKEN_A, "Synthetic dining: 100% of budget"),
        (TOKEN_B, "Synthetic dining: 100% of budget"),
    ]
    assert _state(eighty) == (Status.SENT, 0, "superseded")
    assert _state(hundred)[0] == Status.SENT


def test_80_sent_earlier_does_not_stop_100() -> None:
    _device(TOKEN_A)
    food = CategoryFactory.create(name="Synthetic dining")
    eighty = _budget(80, food.pk)
    client = FakeApnsClient()
    deliver(timezone.now(), client=client)
    assert _state(eighty)[0] == Status.SENT

    hundred = _budget(100, food.pk)
    assert deliver(timezone.now(), client=client) == _counts(sent=1)
    assert _state(hundred)[0] == Status.SENT
    assert [s.push.title for s in client.sent] == [
        "Synthetic dining: 80% of budget",
        "Synthetic dining: 100% of budget",
    ]


@pytest.mark.parametrize(("status", "reason"), [(410, "Unregistered"), (400, "BadDeviceToken")])
def test_410_deactivates_device_and_row_still_sent_to_others(status: int, reason: str) -> None:
    gone = _device(TOKEN_A)
    live = _device(TOKEN_B)
    first = _row(age=timedelta(minutes=2))
    second = _row(age=timedelta(minutes=1))
    client = FakeApnsClient()
    client.answer(TOKEN_A, status, reason)

    assert deliver(timezone.now(), client=client) == _counts(sent=2, devices_dropped=1)

    gone.refresh_from_db()
    live.refresh_from_db()
    assert (gone.is_active, live.is_active) == (False, True)
    # The dead token is dropped at once, so the second row isn't tried on it.
    assert [s.token for s in client.sent] == [TOKEN_A, TOKEN_B, TOKEN_B]
    assert _state(first)[0] == _state(second)[0] == Status.SENT


def test_every_device_dropped_skips_the_row() -> None:
    _device(TOKEN_A)
    n = _row()
    client = FakeApnsClient()
    client.answer(TOKEN_A, 410, "Unregistered")
    assert deliver(timezone.now(), client=client) == _counts(skipped=1, devices_dropped=1)
    assert _state(n) == (Status.SKIPPED, 0, "no_device")


def test_429_retries_then_fails_after_5() -> None:
    _device(TOKEN_A)
    n = _row()
    client = FakeApnsClient()
    client.answer(TOKEN_A, 429, "TooManyRequests")
    now = timezone.now()
    for attempt in range(1, 5):
        assert deliver(now, client=client) == _counts(retry=1)
        assert _state(n) == (Status.PENDING, attempt, "TooManyRequests")
    assert deliver(now, client=client) == _counts(failed=1)
    assert _state(n) == (Status.FAILED, 5, "TooManyRequests")
    assert len(client.sent) == 5
    assert deliver(now, client=client) == _counts()
    assert len(client.sent) == 5


def test_timeout_retry_without_reason_records_retries() -> None:
    _device(TOKEN_A)
    n = _row()
    Notification.objects.filter(pk=n.pk).update(attempts=4)
    client = FakeApnsClient()
    client.answer(TOKEN_A, 0)
    assert deliver(timezone.now(), client=client) == _counts(failed=1)
    assert _state(n) == (Status.FAILED, 5, "retries")


def test_retry_on_one_device_and_sent_on_another_is_sent() -> None:
    _device(TOKEN_A)
    _device(TOKEN_B)
    n = _row()
    client = FakeApnsClient()
    client.answer(TOKEN_A, 503, "ServiceUnavailable")
    assert deliver(timezone.now(), client=client) == _counts(sent=1)
    assert _state(n) == (Status.SENT, 0, "")


def test_403_stops_batch_without_costing_attempts(caplog: pytest.LogCaptureFixture) -> None:
    _device(TOKEN_A)
    rows = [_row(age=timedelta(minutes=3 - i)) for i in range(3)]
    client = FakeApnsClient()
    client.answer(TOKEN_A, 403, "InvalidProviderToken")

    with caplog.at_level(logging.ERROR):
        assert deliver(timezone.now(), client=client) == _counts(config_error=1)

    assert len(client.sent) == 1
    # The row that hit the 403 and the two put back behind it all wait for the next run.
    for n in rows:
        assert _state(n) == (Status.PENDING, 0, "InvalidProviderToken")
        n.refresh_from_db()
        assert n.sent_at is None
    errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert len(errors) == 1
    assert "403" in errors[0].getMessage()
    assert "InvalidProviderToken" in errors[0].getMessage()
    # Nothing is left in `sending`, where it would later turn into failed/unknown.
    assert not Notification.objects.filter(status=Status.SENDING).exists()


def test_403_after_another_device_took_the_row_puts_it_back_with_progress() -> None:
    a = _device(TOKEN_A)
    _device(TOKEN_B)
    first = _row(age=timedelta(minutes=2))
    second = _row(age=timedelta(minutes=1))
    client = FakeApnsClient()
    client.answer(TOKEN_B, 403, "BadTopic")
    assert deliver(timezone.now(), client=client) == _counts(config_error=1)
    # A has it and B doesn't yet. It costs no attempt: the fault is our credentials.
    assert _state(first) == (Status.PENDING, 0, "BadTopic")
    assert first.sent_to == [a.pk]
    assert first.sent_at is None
    assert _state(second) == (Status.PENDING, 0, "BadTopic")
    assert second.sent_to == []


def test_after_a_403_the_next_run_sends_only_to_the_device_it_missed() -> None:
    _device(TOKEN_A)
    _device(TOKEN_B)
    n = _row()
    refused = FakeApnsClient()
    refused.answer(TOKEN_B, 403, "BadTopic")
    deliver(timezone.now(), client=refused)

    client = FakeApnsClient()
    assert deliver(timezone.now(), client=client) == _counts(sent=1)
    assert [s.token for s in client.sent] == [TOKEN_B]
    assert _state(n) == (Status.SENT, 0, "")


def test_403_on_the_only_device_left_never_resends_to_the_ones_reached() -> None:
    a = _device(TOKEN_A)
    b = _device(TOKEN_B)
    _device(TOKEN_C)
    n = _row()
    first = FakeApnsClient()
    first.answer(TOKEN_C, 403, "BadTopic")
    deliver(timezone.now(), client=first)
    assert _state(n)[0] == Status.PENDING
    assert n.sent_to == [a.pk, b.pk]

    # Still refused: A and B are not sent to again, and the row keeps their ids.
    second = FakeApnsClient()
    second.answer(TOKEN_C, 403, "BadTopic")
    assert deliver(timezone.now(), client=second) == _counts(config_error=1)
    assert [s.token for s in second.sent] == [TOKEN_C]
    assert _state(n) == (Status.PENDING, 0, "BadTopic")
    assert n.sent_to == [a.pk, b.pk]


def test_no_device_skips() -> None:
    _device(TOKEN_A, is_active=False)
    n = _row()
    client = FakeApnsClient()
    assert deliver(timezone.now(), client=client) == _counts(skipped=1)
    assert client.sent == []
    assert _state(n) == (Status.SKIPPED, 0, "no_device")


def test_send_after_in_future_is_not_claimed() -> None:
    _device(TOKEN_A)
    now = timezone.now()
    later = _row(send_after=now + timedelta(minutes=5))
    client = FakeApnsClient()
    assert deliver(now, client=client) == _counts()
    assert client.sent == []
    later.refresh_from_db()
    assert later.status == Status.PENDING
    assert later.claimed_at is None


def test_disabled_without_key_leaves_rows_pending(
    settings: Any, caplog: pytest.LogCaptureFixture
) -> None:
    settings.APNS_KEY_ID = ""
    settings.APNS_TEAM_ID = ""
    _device(TOKEN_A)
    n = _row()
    with (
        patch.object(push, "get_secret_store", side_effect=AssertionError("read the key")),
        caplog.at_level(logging.WARNING),
    ):
        assert deliver(timezone.now()) == {"disabled": 1}
    n.refresh_from_db()
    assert (n.status, n.claimed_at) == (Status.PENDING, None)
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1


def test_enabled_without_client_reads_the_key_and_builds_one(settings: Any) -> None:
    settings.APNS_KEY_SECRET_REF = "projects/local/secrets/apns-key"  # noqa: S105 - a ref, not a value
    _device(TOKEN_A)
    _row()
    fake = FakeApnsClient()
    built: dict[str, Any] = {}

    class Store:
        def read(self, ref: str) -> str:
            built["ref"] = ref
            return "synthetic-key"

    def make_client(key_pem: str, key_id: str, team_id: str, topic: str, http: Any) -> Any:
        built["args"] = (key_pem, key_id, team_id, topic)
        return fake

    with (
        patch.object(push, "get_secret_store", return_value=Store()),
        patch.object(push, "ApnsClient", side_effect=make_client),
        patch.object(push, "build_http") as http,
    ):
        assert deliver(timezone.now()) == _counts(sent=1)
    assert built["ref"] == "projects/local/secrets/apns-key"
    assert built["args"] == ("synthetic-key", "KEYID12345", "TEAMID1234", "app.example.spending")
    http.return_value.close.assert_called_once()
    assert len(fake.sent) == 1


def test_logs_carry_no_token_title_or_body(caplog: pytest.LogCaptureFixture) -> None:
    _device(TOKEN_A)
    _device(TOKEN_B)
    _device(TOKEN_C)
    food = CategoryFactory.create(name="Synthetic dining")
    _budget(100, food.pk)
    _row(Notification.Type.LARGE_TRANSACTION, {"transaction_id": 999999})  # render error
    client = FakeApnsClient()
    client.answer(TOKEN_B, 410, "Unregistered")
    client.answer(TOKEN_C, 429, "TooManyRequests")
    with caplog.at_level(logging.DEBUG):
        deliver(timezone.now(), client=client)
        client.answer(TOKEN_A, 403, "BadTopic")
        _row()
        deliver(timezone.now(), client=client)
    assert client.sent
    secrets = {TOKEN_A, TOKEN_B, TOKEN_C, "Synthetic dining", "310.00", "Pension balance due"}
    secrets |= {s.push.title for s in client.sent} | {s.push.body for s in client.sent}
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert caplog.records
    for secret in secrets:
        assert secret not in text


def test_render_error_fails_the_row_and_the_batch_goes_on(
    caplog: pytest.LogCaptureFixture,
) -> None:
    _device(TOKEN_A)
    broken = _row(
        Notification.Type.LARGE_TRANSACTION, {"transaction_id": 999999}, age=timedelta(minutes=2)
    )
    fine = _row(age=timedelta(minutes=1))
    client = FakeApnsClient()
    with caplog.at_level(logging.ERROR):
        assert deliver(timezone.now(), client=client) == _counts(sent=1, failed=1)
    assert _state(broken) == (Status.FAILED, 0, "render_error")
    assert _state(fine)[0] == Status.SENT
    [error] = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert str(broken.pk) in error.getMessage()
    assert "large_transaction" in error.getMessage()


def test_scoped_run_touches_only_given_rows_and_devices() -> None:
    d1 = _device(TOKEN_A)
    _device(TOKEN_B)
    a = _row()
    b = _row()
    client = FakeApnsClient()

    assert deliver(
        timezone.now(), client=client, notification_ids=[a.pk], device_ids=[d1.pk]
    ) == _counts(sent=1)

    assert [s.token for s in client.sent] == [TOKEN_A]
    assert _state(a)[0] == Status.SENT
    b.refresh_from_db()
    assert (b.status, b.claimed_at) == (Status.PENDING, None)


def test_scoped_run_with_no_device_in_scope_skips() -> None:
    _device(TOKEN_A)
    inactive = _device(TOKEN_B, is_active=False)
    a = _row()
    client = FakeApnsClient()
    result = deliver(
        timezone.now(), client=client, notification_ids=[a.pk], device_ids=[inactive.pk]
    )
    assert result == _counts(skipped=1)
    assert client.sent == []
    assert _state(a) == (Status.SKIPPED, 0, "no_device")


def test_scoped_claim_does_not_age_or_supersede_other_rows() -> None:
    d1 = _device(TOKEN_A)
    food = CategoryFactory.create(name="Synthetic dining")
    old = _row(age=timedelta(hours=49))
    eighty = _budget(80, food.pk)
    hundred = _budget(100, food.pk)
    client = FakeApnsClient()

    assert deliver(
        timezone.now(), client=client, notification_ids=[hundred.pk], device_ids=[d1.pk]
    ) == _counts(sent=1)

    assert _state(old) == (Status.PENDING, 0, "")
    assert _state(eighty) == (Status.PENDING, 0, "")
    assert _state(hundred)[0] == Status.SENT


def test_widget_refresh_is_a_background_push() -> None:
    _device(TOKEN_A)
    _row(Notification.Type.WIDGET_REFRESH, {})
    client = FakeApnsClient()
    deliver(timezone.now(), client=client)
    [sent] = client.sent
    assert (sent.push.kind, sent.push.title, sent.push.body, sent.push.link) == (
        "background",
        "",
        "",
        "",
    )


class _Clock:
    """A clock the fake client moves forward on every send."""

    def __init__(self, start: datetime) -> None:
        self.now = start

    def __call__(self) -> datetime:
        return self.now


class _SlowClient(FakeApnsClient):
    def __init__(self, clock: _Clock, per_send: timedelta) -> None:
        super().__init__()
        self.clock, self.per_send = clock, per_send

    def send(self, token: str, environment: str, p: Any, now: Any) -> Any:
        self.clock.now += self.per_send
        return super().send(token, environment, p, now)


def test_run_budget_sits_inside_stuck_after() -> None:
    # A row still `sending` when the next run starts would be lost to failed/unknown.
    assert timedelta(0) < RUN_BUDGET < STUCK_AFTER - timedelta(minutes=1)


def test_run_stops_at_its_budget_and_puts_the_rest_back() -> None:
    _device(TOKEN_A)
    rows = [_row(age=timedelta(minutes=10 - i)) for i in range(5)]
    start = timezone.now()
    clock = _Clock(start)
    # Each send takes 3 minutes, as a send might during an outage of slow timeouts.
    client = _SlowClient(clock, timedelta(minutes=3))

    counts = push._deliver(start, client, None, None, clock=clock)

    # Rows start at 0, 3 and 6 minutes. At 9 the 8-minute budget is spent.
    assert counts == _counts(sent=3, out_of_time=2)
    assert len(client.sent) == 3
    assert [_state(n)[0] for n in rows[:3]] == [Status.SENT] * 3
    for n in rows[3:]:
        assert _state(n) == (Status.PENDING, 0, "out_of_time")
    assert not Notification.objects.filter(status=Status.SENDING).exists()

    # The next run, inside its own budget, sends what was put back.
    later = clock.now
    assert push._deliver(later, client, None, None, clock=clock) == _counts(sent=2)
    assert [_state(n)[0] for n in rows] == [Status.SENT] * 5
    assert [_state(n)[1] for n in rows] == [0] * 5


def test_run_budget_is_measured_from_the_claim() -> None:
    _device(TOKEN_A)
    n = _row()
    start = timezone.now()
    # The clock already reads past the budget when the first row comes up.
    clock = _Clock(start + RUN_BUDGET)
    client = FakeApnsClient()
    assert push._deliver(start, client, None, None, clock=clock) == _counts(out_of_time=1)
    assert client.sent == []
    assert _state(n) == (Status.PENDING, 0, "out_of_time")


def test_deliver_passes_its_clock_to_the_budget() -> None:
    _device(TOKEN_A)
    n = _row()
    start = timezone.now()
    client = FakeApnsClient()
    assert deliver(start, client=client, clock=lambda: start + RUN_BUDGET) == _counts(out_of_time=1)
    assert _state(n) == (Status.PENDING, 0, "out_of_time")


def test_superseded_rows_are_not_put_back_when_time_runs_out() -> None:
    _device(TOKEN_A)
    food = CategoryFactory.create(name="Synthetic dining")
    # The 100% row is older, so the 80% one is still behind it when time runs out.
    hundred = _budget(100, food.pk)
    eighty = _budget(80, food.pk)
    start = timezone.now()
    clock = _Clock(start + RUN_BUDGET)
    counts = push._deliver(start, FakeApnsClient(), None, None, clock=clock)
    assert counts == _counts(superseded=1, out_of_time=1)
    assert _state(eighty) == (Status.SKIPPED, 0, "superseded")
    assert _state(hundred) == (Status.PENDING, 0, "out_of_time")


class TestBudgetBetweenDevices:
    """Each send takes 5 minutes, so with three devices the 8-minute budget runs out after
    the second: A goes at 0, B at 5, and C would start at 10."""

    PER_SEND = timedelta(minutes=5)

    @pytest.fixture(autouse=True)
    def _devices(self) -> None:
        self.devices = [_device(t) for t in (TOKEN_A, TOKEN_B, TOKEN_C)]

    def _run(self, client: FakeApnsClient | None = None) -> tuple[dict[str, int], _SlowClient]:
        start = timezone.now()
        clock = _Clock(start)
        slow = _SlowClient(clock, self.PER_SEND)
        if client is not None:
            slow.answers = client.answers
        return push._deliver(start, slow, None, None, clock=clock), slow

    def test_row_stops_between_devices_and_goes_back_with_progress(self) -> None:
        n = _row()
        counts, client = self._run()
        assert counts == _counts(out_of_time=1)
        assert [s.token for s in client.sent] == [TOKEN_A, TOKEN_B]
        assert _state(n) == (Status.PENDING, 0, "out_of_time")
        assert n.sent_to == [self.devices[0].pk, self.devices[1].pk]

    def test_next_run_sends_only_to_devices_not_reached(self) -> None:
        n = _row()
        self._run()
        counts, client = self._run()
        assert counts == _counts(sent=1)
        assert [s.token for s in client.sent] == [TOKEN_C]
        assert _state(n) == (Status.SENT, 0, "")

    def test_rows_behind_go_back_untouched(self) -> None:
        first = _row(age=timedelta(minutes=2))
        behind = _row(age=timedelta(minutes=1))
        counts, client = self._run()
        assert counts == _counts(out_of_time=2)
        assert len(client.sent) == 2
        assert _state(first)[0] == Status.PENDING
        assert _state(behind) == (Status.PENDING, 0, "out_of_time")
        assert behind.sent_to == []
        assert not Notification.objects.filter(status=Status.SENDING).exists()

    def test_retry_answer_before_the_budget_runs_out_costs_no_attempt(self) -> None:
        # A was busy (429), B took it, and C was never reached: the row goes back.
        n = _row()
        answers = FakeApnsClient()
        answers.answer(TOKEN_A, 429, "TooManyRequests")
        counts, _ = self._run(answers)
        assert counts == _counts(out_of_time=1)
        assert _state(n) == (Status.PENDING, 0, "out_of_time")
        assert n.sent_to == [self.devices[1].pk]
        # The next run tries A again, and C, but never B.
        _, client = self._run()
        assert [s.token for s in client.sent] == [TOKEN_A, TOKEN_C]
        assert _state(n)[0] == Status.SENT

    def test_row_a_phone_has_is_sent_when_the_rest_are_dropped(self) -> None:
        n = _row()
        self._run()
        answers = FakeApnsClient()
        answers.answer(TOKEN_C, 410, "Unregistered")
        counts, client = self._run(answers)
        assert counts == _counts(sent=1, devices_dropped=1)
        assert [s.token for s in client.sent] == [TOKEN_C]
        assert _state(n)[0] == Status.SENT

    def test_row_a_phone_has_is_sent_when_no_device_is_left(self) -> None:
        n = _row()
        self._run()
        Device.objects.filter(apns_token=TOKEN_C).update(is_active=False)
        counts, client = self._run()
        assert counts == _counts(sent=1)
        assert client.sent == []
        assert _state(n)[0] == Status.SENT

    def test_row_a_phone_has_is_sent_even_if_it_went_out_of_date(self) -> None:
        card = AccountFactory.create(type=Account.Type.CARD)
        ends = timezone.localdate() + timedelta(days=20)
        DebtTermsFactory.create(account=card, promo_apr=Decimal("0"), promo_ends_on=ends)
        n = _row(
            Notification.Type.PROMO_ENDING,
            {"account_id": card.pk, "promo_ends_on": ends.isoformat(), "days_left": 20},
        )
        self._run()
        Account.objects.filter(pk=card.pk).update(is_active=False)
        counts, client = self._run()
        assert counts == _counts(sent=1)
        assert client.sent == []
        assert _state(n)[0] == Status.SENT

    def test_device_ids_survive_a_round_trip_through_the_database(self) -> None:
        n = _row()
        self._run()
        fresh = Notification.objects.get(pk=n.pk)
        assert fresh.sent_to == [self.devices[0].pk, self.devices[1].pk]


class TestResolveFacts:
    def _n(self, type: str, payload: dict[str, Any]) -> Notification:
        return _row(type, payload)

    def test_budget_threshold_names_the_category(self) -> None:
        food = CategoryFactory.create(name="Synthetic dining")
        facts = resolve_facts(_budget(80, food.pk), TODAY)
        assert facts["category"] == "Synthetic dining"
        assert facts["threshold"] == 80

    def test_large_transaction_uses_the_reporting_amount_and_category(self) -> None:
        shopping = CategoryFactory.create(name="Synthetic shopping")
        txn = TransactionFactory.create(
            amount=-36000,
            currency="EUR",
            amount_reporting=-31240,
            reporting_currency="GBP",
            fx_rate=Decimal("0.8678"),
            fx_source="ecb",
            flow_kind=FlowKind.SPEND,
            category=shopping,
            merchant="Synthetic Shop",
            description="Synthetic description",
        )
        n = self._n(Notification.Type.LARGE_TRANSACTION, {"transaction_id": txn.pk})
        facts = resolve_facts(n, TODAY)
        assert (facts["amount"], facts["currency"], facts["category"]) == (
            -31240,
            "GBP",
            "Synthetic shopping",
        )
        assert "Synthetic Shop" not in repr(facts)
        assert "Synthetic description" not in repr(facts)
        assert push.render_push(n, TODAY).body == "312.40 GBP · Synthetic shopping"
        assert push.render_push(n, TODAY).link == f"spending://transactions/{txn.pk}"

    def test_large_transaction_without_category(self) -> None:
        txn = TransactionFactory.create(amount=-30000, currency="GBP")
        n = self._n(Notification.Type.LARGE_TRANSACTION, {"transaction_id": txn.pk})
        facts = resolve_facts(n, TODAY)
        assert (facts["amount"], facts["currency"], facts["category"]) == (-30000, "GBP", None)

    def test_weekly_digest_adds_the_month_so_far(self) -> None:
        account = AccountFactory.create()
        groceries = CategoryFactory.create(name="Synthetic groceries")
        for day, amount in ((date(2026, 10, 31), 99999), (date(2026, 11, 2), 83000)):
            TransactionFactory.create(
                account=account,
                booked_on=day,
                amount=-amount,
                amount_reporting=-amount,
                reporting_currency="GBP",
                flow_kind=FlowKind.SPEND,
                category=groceries,
            )
        n = self._n(
            Notification.Type.WEEKLY_DIGEST,
            {"start": "2026-11-02", "end": "2026-11-08", "currency": "GBP", "spend": 41000},
        )
        facts = resolve_facts(n, TODAY)
        assert (facts["month_spend"], facts["month_name"]) == (83000, "November")
        assert push.render_push(n, TODAY).body == "Spent 410.00 GBP; 830.00 GBP so far in November"

    def test_subscription_reads_amount_and_period(self) -> None:
        sub = Subscription.objects.create(
            merchant="synthetic stream",
            interval_days=30,
            typical_amount=999,
            currency="GBP",
            last_seen=date(2026, 11, 1),
        )
        n = self._n(Notification.Type.SUBSCRIPTION_NEW, {"subscription_id": sub.pk})
        facts = resolve_facts(n, TODAY)
        assert (facts["amount"], facts["currency"], facts["period"]) == (999, "GBP", "month")
        assert "synthetic stream" not in repr(facts)
        assert push.render_push(n, TODAY).body == "9.99 GBP every month"

    @pytest.mark.parametrize(
        ("days", "period"),
        [(7, "week"), (30, "month"), (91, "quarter"), (365, "year"), (14, "14 days")],
    )
    def test_subscription_periods(self, days: int, period: str) -> None:
        assert push.period_name(days) == period

    def test_promo_ending_names_the_account_type(self) -> None:
        card = AccountFactory.create(type=Account.Type.CARD, name="Synthetic card 1234")
        DebtTermsFactory.create(
            account=card, promo_apr=Decimal("0.000"), promo_ends_on=date(2027, 1, 12)
        )
        n = self._n(
            Notification.Type.PROMO_ENDING,
            {"account_id": card.pk, "promo_ends_on": "2027-01-12", "days_left": 42},
        )
        facts = resolve_facts(n, TODAY)
        assert facts["account_type"] == "Card"
        assert "Synthetic card 1234" not in repr(facts)
        assert push.render_push(n, TODAY).title == "0% rate ends 12 Jan"

    def test_sync_issue_uses_the_payload_institution(self) -> None:
        n = self._n(
            Notification.Type.SYNC_ISSUE,
            {"connection_id": 1, "institution": "Synthetic Bank", "code": "reauth_required"},
        )
        msg = push.render_push(n, TODAY)
        assert msg.title == "Synthetic Bank isn't syncing"

    def test_month_end_renders_from_the_payload(self) -> None:
        n = self._n(
            Notification.Type.MONTH_END,
            {
                "month": "2026-11",
                "currency": "GBP",
                "spend": 231000,
                "moved": {"saving_investing": -60000},
            },
        )
        assert push.render_push(n, TODAY).body == "Spent 2,310.00 GBP, saved 600.00 GBP"


class TestPromoAtSendTime:
    ENDS = date(2027, 1, 12)

    def _queued(self, rate: str, *, ends: date = ENDS, queued_on: date) -> Notification:
        """A row as queue_promo_warnings writes it at 09:00 local on `queued_on`."""
        card = AccountFactory.create(type=Account.Type.CARD)
        DebtTermsFactory.create(account=card, promo_apr=Decimal(rate), promo_ends_on=ends)
        n = _row(
            Notification.Type.PROMO_ENDING,
            {
                "account_id": card.pk,
                "promo_ends_on": ends.isoformat(),
                "days_left": (ends - queued_on).days,
            },
        )
        queued_at = datetime.combine(queued_on, time(9), tzinfo=LONDON)
        Notification.objects.filter(pk=n.pk).update(created_at=queued_at)
        return n

    @staticmethod
    def _at(day: date, hour: int = 10) -> datetime:
        return datetime.combine(day, time(hour), tzinfo=LONDON)

    @staticmethod
    def _send(at: datetime, client: FakeApnsClient) -> dict[str, int]:
        # The run's time budget reads the clock, so it must agree with the fixed send time.
        return deliver(at, client=client, clock=lambda: at)

    @pytest.mark.parametrize(("rate", "title"), [("1.900", "1.9%"), ("0.000", "0%")])
    def test_title_shows_the_current_promo_rate(self, rate: str, title: str) -> None:
        _device(TOKEN_A)
        self._queued(rate, queued_on=date(2027, 1, 2))
        client = FakeApnsClient()
        assert self._send(self._at(date(2027, 1, 2)), client) == _counts(sent=1)
        assert client.sent[0].push.title == f"{title} rate ends 12 Jan"
        assert client.sent[0].push.body == "Card · 10 days left"

    def test_days_left_counts_from_the_send_date(self) -> None:
        _device(TOKEN_A)
        self._queued("0", queued_on=date(2027, 1, 2))
        client = FakeApnsClient()
        # Queued at 09:00 on 2 Jan with 10 days left, sent 47 hours later.
        assert self._send(self._at(date(2027, 1, 4), 8), client) == _counts(sent=1)
        assert client.sent[0].push.body == "Card · 8 days left"

    def test_days_left_uses_the_local_date(self) -> None:
        # 23:30 UTC on 3 June is 00:30 on 4 June in London, so 8 days are left, not 9.
        _device(TOKEN_A)
        self._queued("0", ends=date(2027, 6, 12), queued_on=date(2027, 6, 2))
        client = FakeApnsClient()
        assert self._send(datetime(2027, 6, 3, 23, 30, tzinfo=UTC), client) == _counts(sent=1)
        assert client.sent[0].push.body == "Card · 8 days left"

    def test_sent_on_the_last_day_says_so(self) -> None:
        _device(TOKEN_A)
        self._queued("0", queued_on=date(2027, 1, 11))
        client = FakeApnsClient()
        assert self._send(self._at(self.ENDS), client) == _counts(sent=1)
        assert client.sent[0].push.body == "Card · ends today"

    def test_promo_already_ended_is_skipped(self) -> None:
        _device(TOKEN_A)
        n = self._queued("0", queued_on=date(2027, 1, 11))
        client = FakeApnsClient()
        assert self._send(self._at(date(2027, 1, 13), 8), client) == _counts(skipped=1)
        assert client.sent == []
        assert _state(n) == (Status.SKIPPED, 0, "promo_ended")

    def test_promo_date_moved_since_queueing_is_skipped(self) -> None:
        # Moving the date queues a fresh warning under a new dedupe key, so this one is stale.
        _device(TOKEN_A)
        n = self._queued("0", queued_on=date(2027, 1, 2))
        DebtTerms.objects.filter(account_id=n.payload["account_id"]).update(
            promo_ends_on=date(2027, 3, 1)
        )
        client = FakeApnsClient()
        assert self._send(self._at(date(2027, 1, 2)), client) == _counts(skipped=1)
        assert client.sent == []
        assert _state(n) == (Status.SKIPPED, 0, "promo_changed")

    def test_terms_removed_since_queueing_is_skipped(self) -> None:
        _device(TOKEN_A)
        n = self._queued("0", queued_on=date(2027, 1, 2))
        DebtTerms.objects.filter(account_id=n.payload["account_id"]).delete()
        client = FakeApnsClient()
        assert self._send(self._at(date(2027, 1, 2)), client) == _counts(skipped=1)
        assert _state(n) == (Status.SKIPPED, 0, "promo_changed")

    def test_deactivated_account_is_skipped(self) -> None:
        _device(TOKEN_A)
        n = self._queued("0", queued_on=date(2027, 1, 2))
        Account.objects.filter(pk=n.payload["account_id"]).update(is_active=False)
        client = FakeApnsClient()
        assert self._send(self._at(date(2027, 1, 2)), client) == _counts(skipped=1)
        assert client.sent == []
        assert _state(n) == (Status.SKIPPED, 0, "account_gone")

    @pytest.mark.parametrize("kind", [Account.Type.CURRENT, Account.Type.SAVINGS])
    def test_account_retyped_away_from_debt_is_skipped(self, kind: str) -> None:
        # The terms row stays behind when the account's type changes, dates and all.
        _device(TOKEN_A)
        n = self._queued("0", queued_on=date(2027, 1, 2))
        Account.objects.filter(pk=n.payload["account_id"]).update(type=kind)
        client = FakeApnsClient()
        assert self._send(self._at(date(2027, 1, 2)), client) == _counts(skipped=1)
        assert client.sent == []
        assert _state(n) == (Status.SKIPPED, 0, "account_gone")

    def test_card_retyped_to_loan_is_still_sent(self) -> None:
        _device(TOKEN_A)
        n = self._queued("0", queued_on=date(2027, 1, 2))
        Account.objects.filter(pk=n.payload["account_id"]).update(type=Account.Type.LOAN)
        client = FakeApnsClient()
        assert self._send(self._at(date(2027, 1, 2)), client) == _counts(sent=1)
        assert client.sent[0].push.body == "Loan · 10 days left"

    def test_deleted_account_is_skipped(self) -> None:
        _device(TOKEN_A)
        n = self._queued("0", queued_on=date(2027, 1, 2))
        account_id = n.payload["account_id"]
        DebtTerms.objects.filter(account_id=account_id).delete()
        Account.objects.filter(pk=account_id).delete()
        client = FakeApnsClient()
        assert self._send(self._at(date(2027, 1, 2)), client) == _counts(skipped=1)
        assert _state(n) == (Status.SKIPPED, 0, "account_gone")

    def test_missing_promo_rate_is_skipped_as_unknown(self) -> None:
        # DebtTerms.clean() refuses this, but a raw update or an old row can still hold it.
        _device(TOKEN_A)
        n = self._queued("0", queued_on=date(2027, 1, 2))
        DebtTerms.objects.filter(account_id=n.payload["account_id"]).update(promo_apr=None)
        client = FakeApnsClient()
        assert self._send(self._at(date(2027, 1, 2)), client) == _counts(skipped=1)
        assert client.sent == []
        assert _state(n) == (Status.SKIPPED, 0, "promo_unknown")

    def test_date_moved_and_moved_back_still_warns_once_for_the_final_date(self) -> None:
        _device(TOKEN_A)
        card = AccountFactory.create(type=Account.Type.CARD)
        first, second = date(2027, 1, 12), date(2027, 1, 20)
        DebtTermsFactory.create(account=card, promo_apr=Decimal("0"), promo_ends_on=first)
        client = FakeApnsClient()

        def queue(day: date) -> int:
            """The daily queue at 09:00 local on `day`. Rows are stamped with the real time
            when written, so date the pending ones to `day` as the fixed-date sends expect."""
            queued = queue_promo_warnings(day)
            at = datetime.combine(day, time(9), tzinfo=LONDON)
            Notification.objects.filter(status=Status.PENDING).update(created_at=at)
            return queued

        def move_to(ends: date) -> None:
            DebtTerms.objects.filter(account=card).update(promo_ends_on=ends)

        # Day 1: queued for the first date, which moves before the push run.
        assert queue(date(2027, 1, 2)) == 1
        move_to(second)
        assert self._send(self._at(date(2027, 1, 2)), client) == _counts(skipped=1)
        # Day 2: the second date is queued, and the date moves back before the push run.
        assert queue(date(2027, 1, 3)) == 1
        move_to(first)
        assert self._send(self._at(date(2027, 1, 3)), client) == _counts(skipped=1)
        assert client.sent == []
        # Day 3: the first date's row is found again and sent.
        assert queue(date(2027, 1, 4)) == 1
        assert self._send(self._at(date(2027, 1, 4)), client) == _counts(sent=1)

        assert [(s.push.title, s.push.body) for s in client.sent] == [
            ("0% rate ends 12 Jan", "Card · 8 days left")
        ]
        first_row = Notification.objects.get(dedupe_key=f"promo:{card.pk}:2027-01-12")
        second_row = Notification.objects.get(dedupe_key=f"promo:{card.pk}:2027-01-20")
        assert _state(first_row)[0] == Status.SENT
        assert _state(second_row) == (Status.SKIPPED, 0, "promo_changed")
        # Once it has gone out, nothing more is queued or sent for that date.
        assert queue(date(2027, 1, 5)) == 0
        assert self._send(self._at(date(2027, 1, 5)), client) == _counts()
        assert len(client.sent) == 1

    def test_missing_rate_on_a_moved_date_is_still_promo_changed(self) -> None:
        _device(TOKEN_A)
        n = self._queued("0", queued_on=date(2027, 1, 2))
        DebtTerms.objects.filter(account_id=n.payload["account_id"]).update(
            promo_apr=None, promo_ends_on=date(2027, 3, 1)
        )
        assert self._send(self._at(date(2027, 1, 2)), FakeApnsClient()) == _counts(skipped=1)
        assert _state(n) == (Status.SKIPPED, 0, "promo_changed")


def test_crash_mid_batch_returns_untouched_rows_and_never_resends_the_one_in_flight() -> None:
    _device(TOKEN_A)
    in_flight = _row(age=timedelta(minutes=2))
    untouched = _row(age=timedelta(minutes=1))

    class Exploding(FakeApnsClient):
        def send(self, token: str, environment: str, p: Any, now: Any) -> Any:
            raise RuntimeError("signing failed")

    with pytest.raises(RuntimeError):
        deliver(timezone.now(), client=Exploding())
    # The row in flight may have gone out, so it stays `sending` and later turns into
    # failed/unknown. The rows behind it were never tried and go back without an attempt.
    assert _state(in_flight) == (Status.SENDING, 0, "")
    assert _state(untouched) == (Status.PENDING, 0, "aborted")


def test_key_that_cannot_sign_stops_before_claiming(
    settings: Any, caplog: pytest.LogCaptureFixture
) -> None:
    _device(TOKEN_A)
    n = _row()

    class Store:
        def read(self, ref: str) -> str:
            return "not a PEM key"

    with (
        patch.object(push, "get_secret_store", return_value=Store()),
        patch.object(push, "build_http") as http,
        caplog.at_level(logging.ERROR),
    ):
        assert deliver(timezone.now()) == {"config_error": 1}
    http.return_value.post.assert_not_called()
    http.return_value.close.assert_called_once()
    n.refresh_from_db()
    assert (n.status, n.attempts, n.claimed_at, n.last_error) == (Status.PENDING, 0, None, "")
    [error] = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert "not a PEM key" not in error.getMessage()
