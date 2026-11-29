"""Discovery name collisions, checked on the staging database with a mock BankSync.

Nothing here calls BankSync. The banks are served by a mock transport through the same
`prepare_run` the staging sync uses. A full discovery run revokes every BankSync connection
that isn't in the list it was given, which would revoke the real staging connections, so
the whole test runs inside a transaction that is always rolled back. Nothing it writes,
and none of the revoking, is ever committed.
"""

import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import httpx
import pytest
from django.db.backends.base.base import BaseDatabaseWrapper


class _Rollback(Exception):
    pass


@contextmanager
def rolled_back() -> Iterator[None]:
    from django.db import transaction

    try:
        with transaction.atomic():
            yield
            raise _Rollback
    except _Rollback:
        pass


class _Store:
    def read(self, ref: str) -> str:
        return "acceptance-key"


def _bank(bank_id: str, name: str, institution_id: str) -> dict[str, Any]:
    return {
        "id": bank_id,
        "institutionId": institution_id,
        "name": name,
        "source": "synthetic",
        "type": "bank",
        "connectionStatus": {"connected": True, "status": "ok", "errorCode": None},
    }


def _client_for(banks: list[dict[str, Any]]) -> Any:
    from connections.connectors.banksync import BankSyncClient

    def handle(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path == "/v1/banks":
            return httpx.Response(200, json={"success": True, "data": banks})
        return httpx.Response(404, json={"success": False})

    http = httpx.Client(base_url=BankSyncClient.BASE_URL, transport=httpx.MockTransport(handle))
    return BankSyncClient(http, "acceptance-key", requests_per_minute=60_000, sleep=lambda _: None)


def test_name_collisions_on_staging(
    db_connection: BaseDatabaseWrapper, monkeypatch: pytest.MonkeyPatch
) -> None:
    from connections.models import Connection, Institution
    from connections.services import banksync_discovery as discovery
    from tests.acceptance.scenario import CONNECTION_PREFIX

    monkeypatch.setattr(discovery, "get_secret_store", lambda: _Store())
    token = uuid.uuid4().hex
    name = f"{CONNECTION_PREFIX}{token} Bank"
    ids = [f"{CONNECTION_PREFIX}{token}-{n}" for n in range(3)]
    # Distinct institution ids, as BankSync sends them, so each bank gets its own institution.
    institution_ids = [f"{CONNECTION_PREFIX}{token}-ins{n}" for n in range(3)]
    banks = [_bank(i, name, ins) for i, ins in zip(ids, institution_ids, strict=True)]
    active_before = set(
        Connection.objects.filter(status=Connection.Status.ACTIVE).values_list("id", flat=True)
    )

    with rolled_back():
        # The second and third banks' first-choice names (with their institution ids) are taken.
        for taken in institution_ids[1:]:
            Institution.objects.create(name=f"{name} ({taken})", connector_type="file")

        plan = discovery.prepare_run(
            all_connections=True, build_client=lambda key: _client_for(banks)
        )
        assert plan.error is None, plan.error
        assert plan.counts["connections_created"] == 3, plan.counts
        assert plan.counts["institutions_created"] == 3, plan.counts
        assert "name_taken" not in plan.counts, plan.counts

        connections = list(
            Connection.objects.filter(external_id__in=ids).select_related("institution")
        )
        assert len(connections) == 3
        names = {c.institution.name for c in connections}
        assert len(names) == 3, names
        assert name in names and f"{name} (2)" in names, names
        assert f"{name} (3)" in names, names

        empty = discovery.prepare_run(
            all_connections=True, build_client=lambda key: _client_for([])
        )
        assert empty.error is None, empty.error
        assert empty.counts["empty_bank_list"] == 1, empty.counts
        assert empty.counts["connections_revoked"] == 0, empty.counts
        statuses = set(
            Connection.objects.filter(external_id__in=ids).values_list("status", flat=True)
        )
        assert statuses == {Connection.Status.ACTIVE}, statuses

    # The rollback undid the revoking: every real connection that was active still is. A
    # scheduled sync may change other things meanwhile, so this checks only what a leaked
    # revoke would break.
    active_after = set(
        Connection.objects.filter(status=Connection.Status.ACTIVE).values_list("id", flat=True)
    )
    assert active_before <= active_after, sorted(active_before - active_after)
    assert not Connection.objects.filter(external_id__in=ids).exists()
    assert not Institution.objects.filter(name__startswith=name).exists()
