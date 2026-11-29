"""Live BankSync checks on staging. They assert shapes and counts, never merchants or amounts."""

import os
from typing import Any

import pytest

from tests.acceptance.conftest import NO_BANKS, SyncRun, require_env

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


def test_live_sync_ingests(acceptance_sync: SyncRun) -> None:
    from connections.models import Connection, RawRecord
    from connections.services.ingest import _local_day_bounds
    from tests.acceptance.conftest import accounts_without_windows, live_banksync_accounts

    accounts = live_banksync_accounts()
    assert accounts.exists(), NO_BANKS
    # Only the live connections: the synthetic `acceptance-` scenario ones could satisfy
    # the checks below without any live data.
    connections = Connection.objects.filter(id__in=accounts.values("connection_id"))
    # Counts and failure codes only: they carry no merchants, amounts or keys.
    assert acceptance_sync.status == "ok", (
        f"sync status {acceptance_sync.status}; ingest counts: {acceptance_sync.ingest_counts()}"
    )
    counts = acceptance_sync.ingest_counts()
    # Ingest doesn't store a read that equals the newest same-kind read from the same local
    # day (it counts it as unchanged), and sandbox data rarely changes between the syncs
    # staging runs every 6 hours and on each deploy. So a fresh sync may add no new rows,
    # and a bound of `begun` would fail although the sync worked. The bound is the start of
    # the local day instead, which is the window ingest compares against. The run's own
    # counts then show that this sync did read something, so a stale database can't pass.
    day_start, _ = _local_day_bounds(acceptance_sync.begun)
    for kind in (RawRecord.Kind.ACCOUNTS, RawRecord.Kind.TRANSACTIONS, RawRecord.Kind.BALANCES):
        fetched = RawRecord.objects.filter(
            connection__in=connections, kind=kind, fetched_at__gte=day_start
        )
        assert fetched.exists(), f"no {kind} raw records for the live connections today"
    reads = counts.get("raw_stored", 0) + counts.get("raw_unchanged", 0)
    assert reads > 0, f"this sync stored or matched no raw reads; ingest counts: {counts}"
    missing = accounts.filter(history_start__isnull=True).count()
    assert missing == 0, f"{missing} active account(s) have no history_start"
    # An empty account passes the ledger check, so a skipped one would too. Ingest stores a
    # window for every account it reads, even an empty one, so check that each has one.
    unread = accounts_without_windows(accounts)
    assert not unread, f"no transactions window stored for live account id(s) {unread}"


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
