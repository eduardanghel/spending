"""Claiming queued pushes and recording what happened to them (spec M5 section 4.3)."""

import threading
from datetime import datetime, timedelta
from itertools import count
from typing import Any
from unittest.mock import patch

import pytest
from django.db import connection
from django.utils import timezone

from notify import services
from notify.models import Device, Notification

Status = Notification.Status
_seq = count()


def _row(
    type: str = Notification.Type.PENSION_REMINDER,
    *,
    age: timedelta = timedelta(minutes=1),
    now: datetime | None = None,
    **fields: Any,
) -> Notification:
    payload = fields.pop("payload", {"account_id": 1, "month": "2026-11"})
    n = Notification.objects.create(
        type=type, payload=payload, dedupe_key=f"test:{next(_seq)}", **fields
    )
    created = (now or timezone.now()) - age
    Notification.objects.filter(pk=n.pk).update(created_at=created)
    n.refresh_from_db()
    return n


def _budget(threshold: int, *, category_id: int = 7, month: str = "2026-11") -> Notification:
    return _row(
        Notification.Type.BUDGET_THRESHOLD,
        payload={
            "category_id": category_id,
            "month": month,
            "threshold": threshold,
            "spent": 24000,
            "limit": 30000,
            "currency": "GBP",
        },
    )


def _status(n: Notification) -> tuple[str, str]:
    n.refresh_from_db()
    return n.status, n.last_error


@pytest.mark.django_db
class TestClaim:
    def test_claims_due_rows_oldest_first_and_marks_them_sending(self) -> None:
        now = timezone.now()
        newer = _row(age=timedelta(minutes=1))
        older = _row(age=timedelta(minutes=5))
        claimed = services.claim_pending(now)
        assert [n.pk for n in claimed] == [older.pk, newer.pk]
        for n in (older, newer):
            n.refresh_from_db()
            assert n.status == Status.SENDING
            assert n.claimed_at == now

    def test_limit_caps_the_claim(self) -> None:
        now = timezone.now()
        rows = [_row(age=timedelta(minutes=10 - i)) for i in range(3)]
        claimed = services.claim_pending(now, limit=2)
        assert [n.pk for n in claimed] == [rows[0].pk, rows[1].pk]
        assert _status(rows[2]) == (Status.PENDING, "")

    def test_rows_older_than_48h_are_skipped_not_claimed(self) -> None:
        now = timezone.now()
        stale = _row(age=timedelta(hours=48, minutes=1))
        fresh = _row(age=timedelta(hours=47))
        claimed = services.claim_pending(now)
        assert [n.pk for n in claimed] == [fresh.pk]
        assert _status(stale) == (Status.SKIPPED, "stale")

    def test_stuck_sending_row_becomes_failed_unknown(self) -> None:
        now = timezone.now()
        stuck = _row(status=Status.SENDING, claimed_at=now - timedelta(minutes=11))
        busy = _row(status=Status.SENDING, claimed_at=now - timedelta(minutes=5))
        assert services.claim_pending(now) == []
        assert _status(stuck) == (Status.FAILED, "unknown")
        # A row another run claimed a moment ago is still that run's to finish.
        assert _status(busy) == (Status.SENDING, "")

    def test_send_after_in_future_is_not_claimed(self) -> None:
        now = timezone.now()
        later = _row(send_after=now + timedelta(minutes=1))
        due = _row(send_after=now - timedelta(minutes=1))
        claimed = services.claim_pending(now)
        assert [n.pk for n in claimed] == [due.pk]
        later.refresh_from_db()
        assert later.status == Status.PENDING
        assert later.claimed_at is None

    def test_only_pending_rows_are_claimed(self) -> None:
        now = timezone.now()
        for status in (Status.SENT, Status.FAILED, Status.SKIPPED):
            _row(status=status)
        assert services.claim_pending(now) == []

    def test_80_and_100_in_one_claim_send_only_100(self) -> None:
        now = timezone.now()
        eighty = _budget(80)
        hundred = _budget(100)
        other_category = _budget(80, category_id=8)
        other_month = _budget(80, month="2026-10")
        claimed = services.claim_pending(now)
        sending = [n.pk for n in claimed if n.status == Status.SENDING]
        assert sending == [hundred.pk, other_category.pk, other_month.pk]
        assert _status(eighty) == (Status.SKIPPED, "superseded")
        # The superseded row comes back too, already skipped, so the caller can count it.
        assert [n.pk for n in claimed if n.status == Status.SKIPPED] == [eighty.pk]

    def test_80_sent_earlier_does_not_stop_100(self) -> None:
        now = timezone.now()
        eighty = _budget(80)
        Notification.objects.filter(pk=eighty.pk).update(status=Status.SENT)
        hundred = _budget(100)
        claimed = services.claim_pending(now)
        assert [n.pk for n in claimed] == [hundred.pk]
        assert claimed[0].status == Status.SENDING

    def test_stale_row_a_phone_has_is_sent_not_skipped(self) -> None:
        now = timezone.now()
        stale = _row(age=timedelta(hours=48, minutes=1), sent_to=[3])
        assert services.claim_pending(now) == []
        # "stale" stays, so we can tell the devices it never reached were given up on.
        assert _status(stale) == (Status.SENT, "stale")
        assert stale.sent_at == now
        assert stale.sent_to == [3]

    def test_stale_row_no_phone_has_is_still_skipped(self) -> None:
        now = timezone.now()
        stale = _row(age=timedelta(hours=48, minutes=1), sent_to=[])
        services.claim_pending(now)
        assert _status(stale) == (Status.SKIPPED, "stale")
        assert stale.sent_at is None

    def test_superseded_80_a_phone_has_is_sent_not_skipped(self) -> None:
        now = timezone.now()
        eighty = _budget(80)
        Notification.objects.filter(pk=eighty.pk).update(sent_to=[3])
        hundred = _budget(100)
        claimed = services.claim_pending(now)
        # It goes to no more devices: the 100% tells the rest everything the 80% would.
        assert [n.pk for n in claimed if n.status == Status.SENDING] == [hundred.pk]
        assert _status(eighty) == (Status.SENT, "superseded")
        assert eighty.sent_at == now
        assert eighty.sent_to == [3]
        # It still comes back with the claim, already finished, so the caller counts it.
        assert [(n.pk, n.status) for n in claimed if n.pk == eighty.pk] == [
            (eighty.pk, Status.SENT)
        ]

    def test_80_outside_the_claim_is_not_superseded(self) -> None:
        now = timezone.now()
        eighty = _budget(80)
        _budget(100)
        services.claim_pending(now, limit=1)
        assert _status(eighty) == (Status.SENDING, "")


@pytest.mark.django_db
class TestScopedClaim:
    def test_scoped_claim_takes_only_given_rows(self) -> None:
        now = timezone.now()
        a = _row()
        b = _row()
        claimed = services.claim_pending(now, notification_ids=[a.pk])
        assert [n.pk for n in claimed] == [a.pk]
        b.refresh_from_db()
        assert b.status == Status.PENDING
        assert b.claimed_at is None

    def test_scoped_claim_does_not_age_or_supersede_other_rows(self) -> None:
        now = timezone.now()
        old = _row(age=timedelta(hours=49))
        stuck = _row(status=Status.SENDING, claimed_at=now - timedelta(minutes=30))
        eighty = _budget(80)
        hundred = _budget(100)
        claimed = services.claim_pending(now, notification_ids=[hundred.pk])
        assert [n.pk for n in claimed] == [hundred.pk]
        assert _status(old) == (Status.PENDING, "")
        assert _status(stuck) == (Status.SENDING, "")
        assert _status(eighty) == (Status.PENDING, "")

    def test_scoped_claim_ages_its_own_rows(self) -> None:
        now = timezone.now()
        old = _row(age=timedelta(hours=49))
        stuck = _row(status=Status.SENDING, claimed_at=now - timedelta(minutes=30))
        assert services.claim_pending(now, notification_ids=[old.pk, stuck.pk]) == []
        assert _status(old) == (Status.SKIPPED, "stale")
        assert _status(stuck) == (Status.FAILED, "unknown")


@pytest.mark.django_db
class TestMarks:
    def _sending(self) -> Notification:
        now = timezone.now()
        _row()
        [n] = services.claim_pending(now)
        return n

    def test_mark_sent_stamps_sent_at(self) -> None:
        n = self._sending()
        services.mark_sent(n)
        n.refresh_from_db()
        assert n.status == Status.SENT
        assert n.sent_at is not None

    def test_mark_retry_counts_attempts_then_fails_at_5(self) -> None:
        now = timezone.now()
        n = self._sending()
        for attempt in range(1, 5):
            assert services.mark_retry(n, "TooManyRequests") == Status.PENDING
            n.refresh_from_db()
            assert (n.status, n.attempts) == (Status.PENDING, attempt)
            assert [c.pk for c in services.claim_pending(now)] == [n.pk]
        assert services.mark_retry(n, "TooManyRequests") == Status.FAILED
        n.refresh_from_db()
        assert (n.status, n.attempts, n.last_error) == (Status.FAILED, 5, "TooManyRequests")

    def test_mark_config_error_keeps_attempts(self) -> None:
        n = self._sending()
        services.mark_config_error(n, "InvalidProviderToken")
        n.refresh_from_db()
        assert (n.status, n.attempts, n.last_error) == (Status.PENDING, 0, "InvalidProviderToken")

    def test_mark_skipped_and_failed_record_the_code(self) -> None:
        a = self._sending()
        services.mark_skipped(a, "no_device")
        assert _status(a) == (Status.SKIPPED, "no_device")
        b = self._sending()
        services.mark_failed(b, "render_error")
        assert _status(b) == (Status.FAILED, "render_error")

    def test_marks_never_revive_a_row_another_run_gave_up_on(self) -> None:
        # A slow run must not put back a row a later run already marked failed/unknown:
        # it may have gone out, so it is never sent again.
        n = self._sending()
        Notification.objects.filter(pk=n.pk).update(status=Status.FAILED, last_error="unknown")
        assert services.mark_retry(n, "TooManyRequests") is None
        assert _status(n) == (Status.FAILED, "unknown")
        assert services.mark_config_error(n, "BadTopic") is False
        assert _status(n) == (Status.FAILED, "unknown")

    def test_deactivate_device(self) -> None:
        device = Device.objects.create(apns_token="ab" * 32)
        services.deactivate_device(device)
        device.refresh_from_db()
        assert device.is_active is False


@pytest.mark.django_db(transaction=True)
def test_concurrent_claims_do_not_overlap() -> None:
    """A claim holds its rows FOR UPDATE until it commits; a second claim skips them
    instead of waiting, and never takes the same row."""
    now = timezone.now()
    rows = [_row(age=timedelta(minutes=10 - i)) for i in range(4)]
    locked, release = threading.Event(), threading.Event()
    results: dict[str, list[int]] = {}
    errors: list[BaseException] = []
    real_lock = services._lock_due
    paused = threading.Lock()

    def held_lock(*args: Any, **kwargs: Any) -> list[Notification]:
        got = real_lock(*args, **kwargs)
        if paused.acquire(blocking=False):  # only the first claim pauses, holding its locks
            locked.set()
            assert release.wait(10)
        return got

    def claim(name: str, limit: int) -> None:
        try:
            results[name] = [n.pk for n in services.claim_pending(now, limit=limit)]
        except BaseException as exc:
            errors.append(exc)
        finally:
            connection.close()

    with patch.object(services, "_lock_due", held_lock):
        first = threading.Thread(target=claim, args=("first", 2))
        first.start()
        try:
            assert locked.wait(10)
            second = threading.Thread(target=claim, args=("second", 10))
            second.start()
            second.join(10)
            # SKIP LOCKED: the second claim finishes while the first still holds its rows.
            assert not second.is_alive(), "second claim waited on the first claim's locks"
        finally:
            release.set()
            first.join(10)
    assert errors == []
    assert results["first"] == [rows[0].pk, rows[1].pk]
    assert results["second"] == [rows[2].pk, rows[3].pk]
    assert set(Notification.objects.values_list("status", flat=True)) == {Status.SENDING}
