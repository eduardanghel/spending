"""The two staging checks that depend on timing outside the code: the API's clock against
the acceptance job's, and a scheduled sync holding the sync lock."""

import datetime as dt
import time
from collections.abc import Callable

import pytest
from django.core.management.base import CommandError
from django.utils import timezone

from ops.models import SyncRequest
from tests.acceptance.api_helpers import CLOCK_SKEW_MARGIN, started_sync_request
from tests.acceptance.statements import SYNC_LOCK_ATTEMPTS, retry_while_sync_locked

LOCKED = "a sync holds the sync lock; nothing was removed, try again later"
BEHIND = dt.timedelta(seconds=-25)


@pytest.mark.django_db
@pytest.mark.parametrize("skew", [BEHIND, dt.timedelta(0)], ids=["behind", "same"])
def test_started_sync_request_is_found_when_the_api_clock_is_behind(skew: dt.timedelta) -> None:
    # `before` is the acceptance job's clock; the API stamps the row with its own clock,
    # which here runs 25 seconds behind, inside CLOCK_SKEW_MARGIN.
    before = timezone.now()
    row = SyncRequest.objects.create(
        requested_at=before + skew, status=SyncRequest.Status.STARTED, execution="sync-abc12"
    )
    assert started_sync_request(before, "sync-abc12") == row


@pytest.mark.django_db
def test_started_sync_request_ignores_other_executions_in_the_window() -> None:
    before = timezone.now()
    SyncRequest.objects.create(
        requested_at=before - dt.timedelta(seconds=1),
        status=SyncRequest.Status.STARTED,
        execution="sync-older",
    )
    row = SyncRequest.objects.create(
        requested_at=before, status=SyncRequest.Status.STARTED, execution="sync-mine"
    )
    assert started_sync_request(before, "sync-mine") == row


def test_clock_skew_margin_is_a_few_seconds_to_a_minute() -> None:
    # Wide enough for real drift between two Cloud Run containers, which NTP keeps far
    # under a second, and small next to the hour a 202 blocks other starts for.
    assert dt.timedelta(seconds=5) <= CLOCK_SKEW_MARGIN <= dt.timedelta(minutes=1)


@pytest.fixture
def pauses(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    slept: list[float] = []
    monkeypatch.setattr(time, "sleep", slept.append)
    return slept


def locked_for(
    attempts: int, error: Exception | None = None
) -> tuple[list[int], Callable[[], str]]:
    calls: list[int] = []

    def command() -> str:
        calls.append(1)
        if len(calls) <= attempts:
            raise error or CommandError(LOCKED)
        return "done"

    return calls, command


def test_lock_retry_runs_the_command_once_the_lock_frees(pauses: list[float]) -> None:
    calls, command = locked_for(2)
    assert retry_while_sync_locked(command) == "done"
    assert len(calls) == 3
    assert len(pauses) == 2


def test_lock_retry_fails_clearly_when_the_lock_never_frees(pauses: list[float]) -> None:
    calls, command = locked_for(SYNC_LOCK_ATTEMPTS)
    with pytest.raises(pytest.fail.Exception, match="sync lock"):
        retry_while_sync_locked(command)
    assert len(calls) == SYNC_LOCK_ATTEMPTS


@pytest.mark.parametrize(
    "error", [CommandError("unknown connection"), ValueError("boom")], ids=["command", "other"]
)
def test_lock_retry_raises_any_other_error_at_once(pauses: list[float], error: Exception) -> None:
    calls, command = locked_for(1, error)
    with pytest.raises(type(error), match=str(error)):
        retry_while_sync_locked(command)
    assert calls == [1]
    assert pauses == []
