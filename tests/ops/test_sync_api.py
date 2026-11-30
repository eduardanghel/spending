"""POST /api/v1/sync: start the sync job at most hourly, within a daily allowance (spec 4.12)."""

import datetime as dt
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import google.auth
import google.auth.exceptions
import httpx
import psycopg
import pytest
from django.conf import settings
from django.db import transaction
from django.test import override_settings
from django.utils import timezone

from identity.services import issue_tokens
from ops import runjobs
from ops.models import JobRun, SyncRequest
from ops.runjobs import RunApiError, execution_name, run_sync_job
from ops.services import PENDING_CUTOFF, SYNC_GAP, SyncOutcome, request_sync
from tests.api.conftest import CheckedClient
from tests.factories import JobRunFactory, SyncRequestFactory, UserFactory

pytestmark = pytest.mark.urls("tests.urlconfs.api")

LONDON = ZoneInfo("Europe/London")
# 20:00 on a winter evening in London: late enough to fit four hourly requests today.
NOW = dt.datetime(2026, 11, 30, 20, 0, tzinfo=LONDON)
FIXTURE = Path(__file__).parents[1] / "fixtures" / "run_api" / "jobs_run_operation.json"


class FakeRunner:
    """Stands in for the Run API. Writes no JobRun, as the real job's row comes later."""

    def __init__(self, execution: str = "sync-abc12", error: Exception | None = None) -> None:
        self.calls = 0
        self.execution = execution
        self.error = error

    def __call__(self) -> str:
        self.calls += 1
        if self.error is not None:
            raise self.error
        return self.execution


@pytest.fixture
def client(db: None) -> CheckedClient:
    user = UserFactory.create(username="sync-test-user")
    c = CheckedClient()
    c.credentials(HTTP_AUTHORIZATION=f"Bearer {issue_tokens(user).access}")
    return c


@pytest.fixture
def runner(monkeypatch: pytest.MonkeyPatch) -> FakeRunner:
    fake = FakeRunner()
    monkeypatch.setattr(runjobs, "run_sync_job", fake)
    return fake


def _request(at: dt.datetime, status: str = SyncRequest.Status.STARTED) -> SyncRequest:
    return SyncRequestFactory.create(requested_at=at, status=status, execution="sync-old")


def _run(at: dt.datetime, trigger: str = JobRun.Trigger.SCHEDULER) -> JobRun:
    return JobRunFactory.create(name="sync", trigger=trigger, started_at=at, status="ok")


def _sync(runner: Callable[[], str], now: dt.datetime = NOW) -> SyncOutcome:
    return request_sync(now=now, runner=runner)


# --- The view -----------------------------------------------------------------------


def test_starts_when_quiet(client: CheckedClient, runner: FakeRunner) -> None:
    response = client.post("/api/v1/sync")
    assert response.status_code == 202
    assert response.json() == {"execution": "sync-abc12"}
    assert runner.calls == 1
    (row,) = SyncRequest.objects.all()
    assert row.status == SyncRequest.Status.STARTED
    assert row.execution == "sync-abc12"


def test_202_answers_with_the_execution_name_the_row_stores(
    client: CheckedClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The column holds 200 characters. The client must get what was stored, not more.
    fake = FakeRunner(execution="sync-" + "x" * 300)
    monkeypatch.setattr(runjobs, "run_sync_job", fake)
    response = client.post("/api/v1/sync")
    assert response.status_code == 202
    (row,) = SyncRequest.objects.all()
    assert len(row.execution) == 200
    assert response.json() == {"execution": row.execution}


def test_refuses_to_run_inside_an_outer_transaction(db: None) -> None:
    # The pending row must commit before the job starts, so a sync started while the job
    # boots sees it. Inside an outer atomic block it wouldn't, so nothing may start.
    runner = FakeRunner()
    with transaction.atomic(), pytest.raises(RuntimeError):
        _sync(runner)
    assert runner.calls == 0
    assert not SyncRequest.objects.exists()


def test_429_before_job_row_exists(client: CheckedClient, runner: FakeRunner) -> None:
    # The first execution hasn't written its JobRun yet. Its SyncRequest must stop the second.
    assert client.post("/api/v1/sync").status_code == 202
    second = client.post("/api/v1/sync")
    assert second.status_code == 429
    assert 3590 <= int(second["Retry-After"]) <= 3600
    assert runner.calls == 1
    assert not JobRun.objects.exists()


def test_429_within_hour_of_a_job_run_via_view(client: CheckedClient, runner: FakeRunner) -> None:
    _run(timezone.now() - dt.timedelta(minutes=20))
    response = client.post("/api/v1/sync")
    assert response.status_code == 429
    assert 2390 <= int(response["Retry-After"]) <= 2400
    assert runner.calls == 0
    assert not SyncRequest.objects.exists()


def test_run_api_error_502(client: CheckedClient, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeRunner(error=RunApiError("run_api_error", status=503))
    monkeypatch.setattr(runjobs, "run_sync_job", fake)
    response = client.post("/api/v1/sync")
    assert response.status_code == 502
    assert response.json() == {"code": "run_api_error"}
    (row,) = SyncRequest.objects.all()
    assert row.status == SyncRequest.Status.FAILED
    assert row.execution == ""


def test_failed_request_does_not_count(
    client: CheckedClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    failing = FakeRunner(error=RunApiError("run_api_error", status=500))
    monkeypatch.setattr(runjobs, "run_sync_job", failing)
    assert client.post("/api/v1/sync").status_code == 502
    working = FakeRunner(execution="sync-retry")
    monkeypatch.setattr(runjobs, "run_sync_job", working)
    response = client.post("/api/v1/sync")
    assert response.status_code == 202
    assert response.json() == {"execution": "sync-retry"}


def test_failed_requests_do_not_use_the_daily_allowance(db: None) -> None:
    for hour in (8, 10, 12, 14, 16, 18):
        _request(NOW.replace(hour=hour), status=SyncRequest.Status.FAILED)
    assert _sync(FakeRunner()).started


@pytest.mark.django_db(transaction=True)
def test_request_committed_before_runner() -> None:
    db = settings.DATABASES["default"]
    seen: list[tuple[Any, ...]] = []

    def runner() -> str:
        # A second session sees only committed rows.
        with psycopg.connect(
            dbname=db["NAME"],
            user=db["USER"],
            password=db["PASSWORD"],
            host=db["HOST"],
            port=db["PORT"] or None,
        ) as other:
            seen.extend(other.execute("select status from ops_syncrequest").fetchall())
        return "sync-abc12"

    assert _sync(runner).started
    assert seen == [("pending",)]


# --- The rules ------------------------------------------------------------------------


def test_429_within_hour(db: None) -> None:
    _run(NOW - dt.timedelta(minutes=59))
    refused = _sync(FakeRunner())
    assert refused == SyncOutcome(started=False, execution=None, retry_after=60)

    JobRun.objects.all().delete()
    _request(NOW - dt.timedelta(minutes=30))
    refused = _sync(FakeRunner())
    assert refused == SyncOutcome(started=False, execution=None, retry_after=1800)


def test_a_pending_request_blocks_too(db: None) -> None:
    _request(NOW - dt.timedelta(minutes=5), status=SyncRequest.Status.PENDING)
    assert not _sync(FakeRunner()).started


def test_a_stale_pending_request_is_marked_failed_and_ignored(db: None) -> None:
    # The API died between committing the row and the Run API's reply, so the row never
    # left pending. Past the cutoff it must not hold the hour.
    stale = _request(NOW - PENDING_CUTOFF - dt.timedelta(seconds=1), status="pending")
    runner = FakeRunner()
    assert _sync(runner).started
    assert runner.calls == 1
    stale.refresh_from_db()
    assert stale.status == SyncRequest.Status.FAILED


def test_stale_pending_requests_do_not_use_the_daily_allowance(db: None) -> None:
    for hour in (8, 10, 12, 14):
        _request(NOW.replace(hour=hour), status=SyncRequest.Status.PENDING)
    assert _sync(FakeRunner()).started
    statuses = set(SyncRequest.objects.exclude(execution="sync-abc12").values_list("status"))
    assert statuses == {(SyncRequest.Status.FAILED,)}


def test_a_refused_call_still_marks_stale_rows_failed(db: None) -> None:
    # The cleanup commits even when another reason refuses the call.
    _run(NOW - dt.timedelta(minutes=30))
    stale = _request(NOW - PENDING_CUTOFF - dt.timedelta(seconds=1), status="pending")
    refused = _sync(FakeRunner())
    assert refused == SyncOutcome(started=False, execution=None, retry_after=1800)
    stale.refresh_from_db()
    assert stale.status == SyncRequest.Status.FAILED


def test_a_pending_request_at_the_cutoff_still_blocks(db: None) -> None:
    fresh = _request(NOW - PENDING_CUTOFF, status=SyncRequest.Status.PENDING)
    refused = _sync(FakeRunner())
    assert refused.started is False
    assert refused.retry_after == int((SYNC_GAP - PENDING_CUTOFF).total_seconds())
    fresh.refresh_from_db()
    assert fresh.status == SyncRequest.Status.PENDING


def test_a_fresh_pending_request_gets_429_via_view(
    client: CheckedClient, runner: FakeRunner
) -> None:
    _request(timezone.now() - dt.timedelta(seconds=30), status=SyncRequest.Status.PENDING)
    response = client.post("/api/v1/sync")
    assert response.status_code == 429
    assert runner.calls == 0


def test_a_stale_pending_request_does_not_block_via_view(
    client: CheckedClient, runner: FakeRunner
) -> None:
    stale = _request(timezone.now() - PENDING_CUTOFF - dt.timedelta(minutes=1), status="pending")
    assert client.post("/api/v1/sync").status_code == 202
    stale.refresh_from_db()
    assert stale.status == SyncRequest.Status.FAILED


def test_pending_cutoff_outlasts_any_live_request() -> None:
    # A request still waiting on the Run API must never be taken for a dead one. Its
    # bound is the adapter's timeout, so the cutoff leaves a wide margin over it.
    assert dt.timedelta(seconds=30 * runjobs.TIMEOUT_SECONDS) <= PENDING_CUTOFF
    assert PENDING_CUTOFF < SYNC_GAP


def test_hour_boundary_and_the_latest_blocker(db: None) -> None:
    # Exactly 60 minutes old no longer blocks. Among blockers, the newest sets Retry-After.
    _run(NOW - dt.timedelta(minutes=60))
    assert _sync(FakeRunner()).started
    SyncRequest.objects.all().delete()
    JobRun.objects.all().delete()
    _run(NOW - dt.timedelta(minutes=50))
    _request(NOW - dt.timedelta(minutes=10, seconds=30))
    assert _sync(FakeRunner()).retry_after == 2970


def test_retry_after_rounds_up_to_a_whole_second(db: None) -> None:
    _run(NOW - dt.timedelta(minutes=59, seconds=59, microseconds=500_000))
    assert _sync(FakeRunner()).retry_after == 1


def test_429_after_4_on_demand_today(db: None) -> None:
    for hour in (8, 10, 12, 14):
        _request(NOW.replace(hour=hour))
    runner = FakeRunner()
    refused = _sync(runner)
    # Next local midnight is four hours away.
    assert refused == SyncOutcome(started=False, execution=None, retry_after=4 * 3600)
    assert runner.calls == 0


def test_three_on_demand_today_still_allowed(db: None) -> None:
    for hour in (8, 10, 12):
        _request(NOW.replace(hour=hour))
    _request(NOW - dt.timedelta(days=1))
    assert _sync(FakeRunner()).started


def test_429_after_8_runs_today(db: None) -> None:
    # Manual and acceptance runs count against the backstop as well as scheduled ones.
    triggers = [JobRun.Trigger.SCHEDULER] * 4 + [JobRun.Trigger.MANUAL] * 3
    triggers.append(JobRun.Trigger.ACCEPTANCE)
    for i, trigger in enumerate(triggers):
        _run(NOW.replace(hour=0, minute=30) + dt.timedelta(hours=2 * i), trigger=trigger)
    assert JobRun.objects.filter(started_at__gt=NOW - dt.timedelta(hours=1)).count() == 0
    refused = _sync(FakeRunner())
    assert refused.started is False
    assert refused.retry_after == 4 * 3600


def test_seven_runs_today_and_one_yesterday_allowed(db: None) -> None:
    for i in range(7):
        _run(NOW.replace(hour=0, minute=30) + dt.timedelta(hours=2 * i))
    _run(NOW.replace(hour=0) - dt.timedelta(minutes=1))
    assert _sync(FakeRunner()).started


def test_today_is_local_time(db: None) -> None:
    # In summer London is UTC+1, so 23:30 UTC on 30 June is already 1 July locally.
    now = dt.datetime(2026, 7, 1, 10, 0, tzinfo=LONDON)
    first = dt.datetime(2026, 6, 30, 23, 30, tzinfo=dt.UTC)
    for i in range(4):
        _request(first + dt.timedelta(hours=2 * i))
    refused = _sync(FakeRunner(), now=now)
    assert refused.started is False
    assert refused.retry_after == 14 * 3600


def test_runner_error_marks_failed_and_reraises(db: None) -> None:
    with pytest.raises(RunApiError):
        _sync(FakeRunner(error=RunApiError("run_api_error", status=403)))
    (row,) = SyncRequest.objects.all()
    assert row.status == SyncRequest.Status.FAILED


# --- The Run API adapter ----------------------------------------------------------------


def _adapter_call(handler: Callable[[httpx.Request], httpx.Response]) -> str:
    http = httpx.Client(transport=httpx.MockTransport(handler))
    with override_settings(GCP_PROJECT="synthetic-project", GCP_REGION="europe-west2"):
        return run_sync_job(http=http, token=lambda: "synthetic-token")


def test_adapter_posts_jobs_run_and_reads_the_execution() -> None:
    seen: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, content=FIXTURE.read_bytes())

    assert _adapter_call(handle) == "sync-abc12"
    (request,) = seen
    assert request.method == "POST"
    assert str(request.url) == (
        "https://run.googleapis.com/v2/projects/synthetic-project/locations/europe-west2/jobs/sync:run"
    )
    assert request.headers["Authorization"] == "Bearer synthetic-token"
    # No overrides: the job runs with the args Terraform gave it.
    assert json.loads(request.content or b"{}") == {}


def test_execution_name_is_tolerant() -> None:
    op = json.loads(FIXTURE.read_text())
    assert execution_name(op) == "sync-abc12"
    bare = {"name": "projects/p/locations/r/jobs/sync/executions/sync-x"}
    assert execution_name(bare) == "sync-x"
    assert execution_name({"metadata": {"name": 7}, "name": "operations/op-1"}) == "op-1"
    assert execution_name({}) == ""
    assert execution_name([]) == ""


@pytest.mark.parametrize("status", [400, 403, 404, 429, 500, 503])
def test_adapter_non_2xx_raises_without_the_body(status: int) -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, json={"error": {"message": "synthetic-upstream-detail"}})

    with pytest.raises(RunApiError) as caught:
        _adapter_call(handle)
    assert caught.value.code == "run_api_error"
    assert caught.value.status == status
    assert "synthetic-upstream-detail" not in str(caught.value)


def test_adapter_network_error_raises_run_api_error() -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("synthetic refused", request=request)

    with pytest.raises(RunApiError) as caught:
        _adapter_call(handle)
    assert caught.value.status is None
    assert caught.value.__cause__ is None


def test_adapter_bad_json_on_2xx_still_counts_as_started() -> None:
    # A 2xx means the execution was created. Marking it failed would let a retry start a second.
    def handle(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"not json")

    assert _adapter_call(handle) == ""


@override_settings(GCP_PROJECT="")
def test_adapter_without_a_project_makes_no_call() -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no call expected")

    http = httpx.Client(transport=httpx.MockTransport(handle))
    with pytest.raises(RunApiError):
        run_sync_job(http=http, token=lambda: "synthetic-token")


def test_token_error_raises_run_api_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def no_creds(**kwargs: Any) -> Any:
        raise google.auth.exceptions.DefaultCredentialsError("synthetic")  # type: ignore[no-untyped-call]

    monkeypatch.setattr(google.auth, "default", no_creds)
    with pytest.raises(RunApiError) as caught:
        runjobs.google_token()
    assert caught.value.code == "run_api_error"
