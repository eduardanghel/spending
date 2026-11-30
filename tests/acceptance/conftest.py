import contextlib
import io
import json
import logging
import os
import sys
import time
import urllib.error
import urllib.request
import uuid
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any, TextIO

import pytest
from django.core.management import CommandError, call_command
from django.db.backends.base.base import BaseDatabaseWrapper
from django.utils import timezone

from spending.logging import JsonFormatter

if TYPE_CHECKING:
    from django.db.models import QuerySet

    from connections.models import Account

NO_BANKS = (
    "no active BankSync connection with accounts: link one low-traffic account in the "
    "staging BankSync workspace (issue M2-H1)"
)
SETTLE_DAYS = 4  # newer live rows may still be waiting for their rate to be published


class Headers(Mapping[str, str]):
    """Response headers, looked up without regard to case, as HTTP names are.

    Cloud Run sends them in lower case, so `headers["Retry-After"]` must still find
    `retry-after`.
    """

    def __init__(self, items: Mapping[str, str]) -> None:
        self._items = {name.lower(): value for name, value in items.items()}

    def __getitem__(self, name: str) -> str:
        return self._items[name.lower()]

    def __iter__(self) -> Iterator[str]:
        return iter(self._items)

    def __len__(self) -> int:
        return len(self._items)

    def __repr__(self) -> str:
        return f"Headers({self._items!r})"


@dataclass(frozen=True)
class Response:
    status: int
    headers: Mapping[str, str]
    body: Any  # parsed JSON, or text when the body isn't JSON

    def __post_init__(self) -> None:
        object.__setattr__(self, "headers", Headers(self.headers))


Get = Callable[[str], tuple[int, Any]]
Fetch = Callable[..., Response]


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


def require_env(name: str) -> str:
    """Return an env var; if unset, fail on staging or prod and skip elsewhere."""
    value = os.environ.get(name, "")
    if not value:
        if os.environ.get("ENVIRONMENT") in ("staging", "prod"):
            pytest.fail(f"{name} is not set on {os.environ['ENVIRONMENT']}; cannot check")
        pytest.skip(f"no {name}; run against a database to check")
    return value


@pytest.fixture(scope="session")
def api_url() -> str:
    url = os.environ.get("API_URL", "")
    if not url:
        pytest.fail("API_URL is not set; acceptance tests run against a deployed environment")
    return url.rstrip("/")


def assert_canonical_next(link: str | None, api_url: str, path: str) -> str:
    """A `next` link starts with the api's own https URL and keeps the endpoint's path."""
    from urllib.parse import urlparse

    assert link, f"{path} had no next link"
    assert link.startswith(f"{api_url}/"), f"{path}'s next link {link} doesn't start with {api_url}"
    parsed = urlparse(link)
    assert parsed.scheme == "https", f"{path}'s next link {link} isn't https"
    assert parsed.path == path, f"{path}'s next link {link} points at {parsed.path}"
    return link


FETCH_ATTEMPTS = 3
FETCH_RETRY_PAUSE_SECONDS = 2
# What a dropped connection or a timeout raises. HTTPError is a URLError too, but `_send`
# turns it into a Response first, so a 4xx or 5xx is never retried.
DROPPED = (urllib.error.URLError, TimeoutError, ConnectionError)
SAFE_METHODS = ("GET", "HEAD", "OPTIONS")


def make_fetch(api_url: str) -> Fetch:
    """GET a URL or path on the deployed API, or POST when json_body is given.

    `method` overrides that (PATCH, PUT, or a bodiless POST).

    4xx and 5xx are returned, not raised. A dropped connection or a timeout is retried, but
    only for a GET (or HEAD, OPTIONS) or a call passing `retry_safe=True`: a write may have
    reached the server before the connection dropped, and sending it again could apply it
    twice.
    """

    def _fetch(
        url_or_path: str,
        *,
        headers: dict[str, str] | None = None,
        follow_redirects: bool = True,
        json_body: Any = None,
        method: str | None = None,
        retry_safe: bool = False,
    ) -> Response:
        url = url_or_path if "://" in url_or_path else api_url + url_or_path
        send = {"Accept": "application/json", **(headers or {})}
        data = None
        if json_body is not None:
            data = json.dumps(json_body).encode()
            send["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=send, method=method)  # noqa: S310
        attempts = FETCH_ATTEMPTS if retry_safe or req.get_method() in SAFE_METHODS else 1
        for attempt in range(attempts):
            try:
                return _send(req, follow_redirects)
            except DROPPED:
                if attempt == attempts - 1:
                    raise
                time.sleep(FETCH_RETRY_PAUSE_SECONDS)
        raise AssertionError("unreachable")

    return _fetch


def _send(req: urllib.request.Request, follow_redirects: bool) -> Response:
    opener = urllib.request.build_opener(*([] if follow_redirects else [_NoRedirect]))
    try:
        resp = opener.open(req, timeout=30)
    except urllib.error.HTTPError as err:
        resp = err
    with resp:
        text = resp.read().decode()
        try:
            body: Any = json.loads(text)
        except json.JSONDecodeError:
            body = text
        return Response(resp.status, dict(resp.headers.items()), body)


@pytest.fixture(scope="session")
def fetch(api_url: str) -> Fetch:
    """`make_fetch` for the deployed API."""
    return make_fetch(api_url)


@pytest.fixture(scope="session")
def admin_url() -> str:
    url = os.environ.get("ADMIN_URL", "")
    if not url:
        pytest.fail(
            "ADMIN_URL is not set; Terraform sets it on the acceptance job, "
            "so the admin service is missing or the job is stale"
        )
    return url.rstrip("/")


@pytest.fixture(scope="session")
def get(fetch: Fetch) -> Get:
    """GET a path on the deployed API and return (status, parsed JSON or text)."""

    def _get(path: str) -> tuple[int, Any]:
        resp = fetch(path)
        return resp.status, resp.body

    return _get


@pytest.fixture(scope="session")
def django_settings() -> None:
    """Configure Django the way the deployed workload does."""
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "spending.settings")
    import django

    django.setup()


@pytest.fixture(scope="session")
def db_connection(django_settings: None) -> Iterator[BaseDatabaseWrapper]:
    """The Django database connection for the deployed environment.

    On staging or prod a missing database fails: a silent skip would mark the
    criterion as passing with no evidence. Elsewhere it skips. Tests using it
    only read, or delete what they write.
    """
    if not os.environ.get("DATABASE_URL"):
        require_env("DATABASE_URL")
    from django.db import connection

    yield connection


@pytest.fixture
def api_token(db_connection: BaseDatabaseWrapper) -> Iterator[str]:
    """An access token for a throwaway user. Deleting the user removes its refresh tokens."""
    from django.contrib.auth import get_user_model

    from identity.services import issue_tokens

    username = f"acceptance-{uuid.uuid4().hex[:12]}"
    user = get_user_model().objects.create_user(username, password=None)
    try:
        yield issue_tokens(user).access
    finally:
        user.delete()


@pytest.fixture
def sync_lock(db_connection: BaseDatabaseWrapper) -> Iterator[None]:
    """Runs under the sync lock, so a real sync can't change the rows the test counts."""
    from ops.locks import job_lock
    from tests.acceptance.scenario import LOCK_WAIT_SECONDS

    with job_lock("sync", wait_seconds=LOCK_WAIT_SECONDS) as got:
        if not got:
            pytest.fail(
                f"another sync held the job lock for {LOCK_WAIT_SECONDS}s; the check "
                "can't run alongside it"
            )
        yield


@dataclass(frozen=True, slots=True)
class SyncRun:
    id: int
    status: str
    stages: Any
    begun: datetime  # taken before the run started, so records can be told apart from older ones

    def counts(self, stage: str) -> dict[str, Any]:
        entry = next((e for e in self.stages if e.get("name") == stage), None)
        assert entry is not None, f"the acceptance sync (status {self.status}) had no {stage} stage"
        counts: dict[str, Any] = entry["counts"]
        return counts

    def ingest_counts(self) -> dict[str, Any]:
        return self.counts("ingest")


@pytest.fixture(scope="session")
def acceptance_sync(db_connection: BaseDatabaseWrapper) -> Iterator[SyncRun]:
    """Run the live sync once per acceptance run and hand over its JobRun, failed or not."""
    from ops.models import JobRun

    if os.environ.get("ENVIRONMENT") not in ("staging", "prod"):
        pytest.skip("the live BankSync sync only runs on staging")
    begun = timezone.now()
    try:
        # A failed sync is diagnosed from its JobRun by the tests that use it.
        with contextlib.suppress(CommandError):
            call_command("sync", "--trigger", "acceptance", "--lock-wait", "600")
        run = (
            JobRun.objects.filter(
                name=JobRun.Name.SYNC, trigger=JobRun.Trigger.ACCEPTANCE, started_at__gte=begun
            )
            .order_by("-started_at")
            .first()
        )
        if run is None:
            pytest.fail("sync left no acceptance JobRun")
        yield SyncRun(run.id, run.status, run.stages, begun)
    finally:
        JobRun.objects.filter(trigger=JobRun.Trigger.ACCEPTANCE, started_at__gte=begun).delete()


def live_banksync_accounts() -> "QuerySet[Account]":
    """Active accounts on active BankSync connections, without the synthetic scenario's."""
    from connections.models import Account, Connection
    from tests.acceptance.scenario import CONNECTION_PREFIX

    return (
        Account.objects.filter(
            connection__institution__connector_type="banksync",
            connection__status=Connection.Status.ACTIVE,
            is_active=True,
        )
        .exclude(connection__external_id__startswith=CONNECTION_PREFIX)
        .select_related("connection")
        .order_by("id")
    )


def accounts_without_windows(accounts: "QuerySet[Account]") -> list[int]:
    """Ids of accounts that no stored transactions read covers.

    Ingest stores at least one window for every account it reads, even when the provider
    sends no rows, so an account without one was skipped.
    """
    from django.db.models import Exists, OuterRef

    from connections.models import RawRecord

    windows = RawRecord.objects.filter(
        connection_id=OuterRef("connection_id"),
        kind=RawRecord.Kind.TRANSACTIONS,
        account_external_id=OuterRef("external_id"),
    )
    return list(accounts.exclude(Exists(windows)).values_list("id", flat=True))


def accounts_missing_booked_rows(accounts: "Iterable[Account]") -> list[int]:
    """Ids of accounts whose stored windows hold a booked row but whose ledger is empty.

    An account the provider sends no rows for (a brokerage, a dormant pot) legitimately
    has no transactions. Pending rows are left out because a later read may sweep them.
    """
    from connections.domain.banksync import parse_window
    from connections.models import RawRecord
    from ledger.models import Transaction

    missing = []
    for account in accounts:
        windows = RawRecord.objects.filter(
            connection_id=account.connection_id,
            kind=RawRecord.Kind.TRANSACTIONS,
            account_external_id=account.external_id,
        )
        booked = any(
            not row.pending
            for record in windows.iterator()
            for row in parse_window(record.payload).rows
        )
        if booked and not Transaction.objects.filter(account=account).exists():
            missing.append(account.id)
    return missing


class Recorder(io.TextIOBase):
    """Writes through to a stream and keeps a copy of exactly what was written."""

    def __init__(self, stream: TextIO) -> None:
        self.stream = stream
        self.written = io.StringIO()

    def write(self, text: str) -> int:
        self.written.write(text)
        return self.stream.write(text)

    def flush(self) -> None:
        self.stream.flush()


def root_json_formatter() -> JsonFormatter:
    for handler in logging.getLogger().handlers:
        if isinstance(handler.formatter, JsonFormatter):
            return handler.formatter
    raise AssertionError("no root handler uses JsonFormatter")


@contextmanager
def logging_to_real_stdout(
    logger_name: str, capsys: pytest.CaptureFixture[str]
) -> Iterator[tuple[logging.Logger, Recorder]]:
    """Let `logger_name` write JSON log lines to the real stdout, and record them.

    Pytest captures stdout, and the deployed root handler holds the capture buffer.
    Log with capture suspended, to the real stdout, so the line reaches Cloud Logging
    once at log time and not again in the -rA reprint. Pytest's -q progress dots
    share that stdout and leave the line open, and Cloud Logging only parses a line
    that is pure JSON, so end the open line first. The recorder then holds a leading
    newline and one JSON line per record.
    """
    assert sys.__stdout__ is not None
    out = Recorder(sys.__stdout__)
    handler = logging.StreamHandler(out)
    handler.setFormatter(root_json_formatter())
    logger = logging.getLogger(logger_name)
    old_propagate = logger.propagate
    logger.propagate = False
    logger.addHandler(handler)
    try:
        with capsys.disabled():
            out.write("\n")
            yield logger, out
            out.flush()
    finally:
        logger.removeHandler(handler)
        logger.propagate = old_propagate
