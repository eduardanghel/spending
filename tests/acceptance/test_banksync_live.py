"""Live BankSync checks on staging. They assert shapes and counts, never merchants or amounts."""

import contextlib
import os
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

import pytest
from django.core.management import CommandError, call_command
from django.db.backends.base.base import BaseDatabaseWrapper
from django.utils import timezone

from tests.acceptance.conftest import require_env

NO_BANKS = (
    "no active BankSync connection with accounts: link one low-traffic account in the "
    "staging BankSync workspace (issue M2-H1)"
)
PLAN_TIERS = {"standard", "professional", "business", "enterprise"}
# Every scope BankSync documents (https://banksync.io/docs/api/api-keys). None of them
# moves money: the write scopes manage the BankSync workspace, feeds and connections, and
# Eddie ruled on #20 that the key may hold them for now. A scope outside this list is new
# to BankSync and has to be read before the key is trusted with it.
KNOWN_SCOPES = frozenset(
    {
        "account:read",
        "automation_outputs:read",
        "automations:read",
        "automations:write",
        "banks:read",
        "banks:write",
        "content:read",
        "content:write",
        "dashboards:read",
        "dashboards:write",
        "enrichments:read",
        "enrichments:write",
        "feed_sync:write",
        "feedback:write",
        "feeds:read",
        "feeds:write",
        "institutions:read",
        "integrations:read",
        "integrations:write",
        "jobs:read",
        "jobs:write",
        "mailboxes:read",
        "mailboxes:write",
        "marketplace:read",
        "marketplace:write",
        "notifications:write",
        "portals:read",
        "portals:write",
        "support:read",
        "support:write",
        "tables:read",
        "tables:write",
        "workspaces:read",
        "workspaces:write",
    }
)


def test_staging_key_scopes_are_known(django_settings: None) -> None:
    from django.conf import settings

    from connections.connectors.banksync import BankSyncClient, make_http_client
    from connections.secrets import SecretNotFound, get_secret_store

    if os.environ.get("ENVIRONMENT") not in ("staging", "prod"):
        pytest.skip("the BankSync key is only checked on staging")
    require_env("GOOGLE_CLOUD_PROJECT")
    try:
        key = get_secret_store().read(settings.BANKSYNC_SECRET_REF)
    except SecretNotFound:
        pytest.fail(
            "the BankSync key has no value: set up the staging BankSync account (issue M2-H1)"
        )
    client = BankSyncClient(
        make_http_client(), key, requests_per_minute=settings.BANKSYNC_REQUESTS_PER_MINUTE
    )
    body = client.get("/v1/whoami").body
    # The client has already checked `success`. Fields may sit under `data` or at the top.
    data: dict[str, Any] = body["data"] if isinstance(body.get("data"), dict) else body
    scopes = data.get("scopes")
    assert data.get("authMethod") == "apiKey", f"authMethod is {data.get('authMethod')!r}"
    assert isinstance(scopes, list) and scopes, "the key has no scopes"
    assert "banks:read" in scopes, "the key can't read banks: it needs banks:read"
    unknown = sorted(str(s) for s in scopes if s not in KNOWN_SCOPES)
    assert not unknown, (
        f"the key holds scopes BankSync didn't document when this test was written: {unknown}. "
        "Check https://banksync.io/docs/api/api-keys that none can move money, then add them"
    )
    assert data.get("planTier") in PLAN_TIERS, f"planTier is {data.get('planTier')!r}"


@dataclass(frozen=True, slots=True)
class SyncRun:
    id: int
    status: str
    stages: Any

    def ingest_counts(self) -> dict[str, Any]:
        ingest = next((e for e in self.stages if e.get("name") == "ingest"), None)
        assert ingest is not None, f"the acceptance sync (status {self.status}) had no ingest stage"
        counts: dict[str, Any] = ingest["counts"]
        return counts


@pytest.fixture(scope="module")
def acceptance_sync(db_connection: BaseDatabaseWrapper) -> Iterator[SyncRun]:
    """Run the sync once for this module and hand over the JobRun it left, failed or not."""
    from ops.models import JobRun

    if os.environ.get("ENVIRONMENT") not in ("staging", "prod"):
        pytest.skip("the live BankSync sync only runs on staging")
    begun = timezone.now()
    try:
        # A failed sync is diagnosed from its JobRun by the tests below.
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
        yield SyncRun(run.id, run.status, run.stages)
    finally:
        JobRun.objects.filter(trigger=JobRun.Trigger.ACCEPTANCE, started_at__gte=begun).delete()


def test_live_sync_ingests(acceptance_sync: SyncRun) -> None:
    from connections.models import Account, Connection, RawRecord

    connections = Connection.objects.filter(
        institution__connector_type="banksync", status=Connection.Status.ACTIVE
    )
    assert connections.exists(), NO_BANKS
    accounts = Account.objects.filter(connection__in=connections, is_active=True)
    assert accounts.exists(), NO_BANKS
    # Counts and failure codes only: they carry no merchants, amounts or keys.
    assert acceptance_sync.status == "ok", (
        f"sync status {acceptance_sync.status}; ingest counts: {acceptance_sync.ingest_counts()}"
    )
    for kind in (RawRecord.Kind.ACCOUNTS, RawRecord.Kind.TRANSACTIONS, RawRecord.Kind.BALANCES):
        assert RawRecord.objects.filter(connection__in=connections, kind=kind).exists(), (
            f"no {kind} raw records for the BankSync connections"
        )
    missing = accounts.filter(history_start__isnull=True).count()
    assert missing == 0, f"{missing} active account(s) have no history_start"


def test_ingest_counts_have_no_rate_limit(acceptance_sync: SyncRun) -> None:
    from connections.models import Connection

    counts = acceptance_sync.ingest_counts()
    # Ingest counts every failed connection by its code, so this can fail for real.
    assert "failed_rate_limited" not in counts, (
        f"sync status {acceptance_sync.status}; ingest counts: {counts}"
    )
    limited = Connection.objects.filter(
        institution__connector_type="banksync", last_error="rate_limited"
    ).count()
    assert limited == 0, f"{limited} BankSync connection(s) ended rate limited; counts: {counts}"
