import logging
from collections.abc import Callable, Iterator
from datetime import UTC, date, datetime

import pytest
from django.utils import timezone

from connections.connectors import registry
from connections.connectors.base import AccountInfo, Connector, ConnectorError
from connections.models import Connection, Institution, RawRecord
from ledger.pipeline import StageContext
from ledger.services.failures import record_connection_failure, record_connection_ok
from ledger.stages import IngestStage, PlaceholderStage
from notify.models import Notification
from ops import stages
from tests.fakes.connector import FakeConnector

pytestmark = pytest.mark.django_db

TODAY = date(2026, 11, 28)


@pytest.fixture(autouse=True)
def _isolated_registry() -> Iterator[None]:
    saved = dict(registry._FACTORIES)
    yield
    registry._FACTORIES.clear()
    registry._FACTORIES.update(saved)


def _connection(name: str, status: str = "active", connector_type: str = "banksync") -> Connection:
    institution = Institution.objects.create(name=name, country="GB", connector_type=connector_type)
    return Connection.objects.create(institution=institution, status=status)


def _healthy() -> FakeConnector:
    return FakeConnector(accounts=[AccountInfo("acc-1", "Synthetic", "GBP", "current")])


def _by_id(fakes: dict[int, Connector]) -> Callable[[Connection], Connector]:
    return lambda connection: fakes[connection.id]


def test_one_connection_failing_does_not_stop_the_next(
    caplog: pytest.LogCaptureFixture,
) -> None:
    broken, fine = _connection("Synthetic Bank A"), _connection("Synthetic Bank B")
    failing = FakeConnector(
        errors={("list_accounts",): ConnectorError("provider_unavailable", status=503)}
    )
    healthy = _healthy()
    stage = IngestStage(_by_id({broken.id: failing, fine.id: healthy}))

    with caplog.at_level(logging.ERROR, logger="ledger.stages"):
        result = stage.run(StageContext())

    assert result.name == "ingest"
    assert result.ok is False
    assert result.counts["connections_failed"] == 1
    assert result.counts["connections_ok"] == 1
    assert result.counts["accounts"] == 1

    broken.refresh_from_db()
    fine.refresh_from_db()
    assert (broken.status, broken.last_error) == ("error", "provider_unavailable")
    assert (fine.status, fine.last_error) == ("active", "")
    assert fine.last_synced_at is not None
    assert broken.last_synced_at is None
    assert RawRecord.objects.filter(connection=fine).exists()

    note = Notification.objects.get()
    assert note.type == Notification.Type.SYNC_ISSUE
    assert note.dedupe_key == f"sync_issue:{broken.id}:provider_unavailable:{timezone.localdate()}"
    assert note.payload == {
        "connection_id": broken.id,
        "institution": "Synthetic Bank A",
        "code": "provider_unavailable",
    }
    errors = [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR]
    assert errors == [f"connection {broken.id} failed: provider_unavailable"]


def test_failures_are_counted_by_code() -> None:
    limited, down, fine = (_connection(f"Synthetic Bank {n}") for n in "ABC")
    fakes: dict[int, Connector] = {
        limited.id: FakeConnector(
            errors={("list_accounts",): ConnectorError("rate_limited", status=429)}
        ),
        down.id: FakeConnector(errors={("list_accounts",): ValueError("synthetic")}),
        fine.id: _healthy(),
    }
    counts = IngestStage(_by_id(fakes)).run(StageContext()).counts
    assert counts["failed_rate_limited"] == 1
    assert counts["failed_internal_error"] == 1
    assert counts["connections_failed"] == 2
    assert "failed_provider_unavailable" not in counts


def test_all_connections_ok_gives_ok_result() -> None:
    a, b = _connection("Synthetic Bank A"), _connection("Synthetic Bank B")
    result = IngestStage(_by_id({a.id: _healthy(), b.id: _healthy()})).run(StageContext())
    assert result.ok is True
    assert result.counts["connections_ok"] == 2
    assert result.counts.get("connections_failed", 0) == 0


def test_success_after_failure_clears_the_error() -> None:
    conn = _connection("Synthetic Bank A", status="error")
    Connection.objects.filter(id=conn.id).update(last_error="provider_unavailable")
    IngestStage(_by_id({conn.id: _healthy()})).run(StageContext())
    conn.refresh_from_db()
    assert (conn.status, conn.last_error) == ("active", "")


def test_unexpected_exception_is_an_internal_error_for_that_connection(
    caplog: pytest.LogCaptureFixture,
) -> None:
    broken, fine = _connection("Synthetic Bank A"), _connection("Synthetic Bank B")
    boom = FakeConnector(errors={("list_accounts",): ValueError("row with CANARY merchant")})
    stage = IngestStage(_by_id({broken.id: boom, fine.id: _healthy()}))

    with caplog.at_level(logging.ERROR, logger="ledger.stages"):
        result = stage.run(StageContext())

    assert result.ok is False
    broken.refresh_from_db()
    fine.refresh_from_db()
    assert (broken.status, broken.last_error) == ("error", "internal_error")
    assert fine.status == "active"
    record = next(r for r in caplog.records if r.levelno >= logging.ERROR)
    assert record.getMessage() == f"connection {broken.id} failed: internal_error"
    assert record.exc_info is not None
    assert "CANARY" not in record.getMessage()


def test_factory_error_is_that_connections_failure() -> None:
    broken, fine = _connection("Synthetic Bank A"), _connection("Synthetic Bank B")

    def factory(connection: Connection) -> Connector:
        if connection.id == broken.id:
            raise ConnectorError("auth_failed", status=401)
        return _healthy()

    result = IngestStage(factory).run(StageContext())
    assert result.ok is False
    broken.refresh_from_db()
    assert broken.last_error == "auth_failed"
    assert Connection.objects.get(id=fine.id).status == "active"


def test_notification_once_per_day_per_code() -> None:
    conn = _connection("Synthetic Bank A")

    def failing(_: Connection) -> Connector:
        return FakeConnector(errors={("list_accounts",): ConnectorError("provider_unavailable")})

    IngestStage(failing).run(StageContext())
    IngestStage(failing).run(StageContext())
    assert Notification.objects.count() == 1

    record_connection_failure(conn.id, "rate_limited", today=timezone.localdate())
    assert Notification.objects.count() == 2
    record_connection_failure(conn.id, "provider_unavailable", today=date(2099, 1, 1))
    assert Notification.objects.count() == 3


def test_reauth_required_marks_expired() -> None:
    conn = _connection("Synthetic Bank A")
    fake = FakeConnector(errors={("list_accounts",): ConnectorError("reauth_required")})
    result = IngestStage(lambda _: fake).run(StageContext())
    assert result.ok is False
    conn.refresh_from_db()
    assert (conn.status, conn.last_error) == ("expired", "reauth_required")


def test_record_connection_failure_cuts_last_error_to_64() -> None:
    conn = _connection("Synthetic Bank A")
    record_connection_failure(conn.id, "x" * 100, today=TODAY)
    conn.refresh_from_db()
    assert conn.last_error == "x" * 64


def test_record_connection_failure_status_overrides_the_codes_default() -> None:
    conn = _connection("Synthetic Bank A")
    record_connection_failure(conn.id, "banksync:login_required", today=TODAY, status="expired")
    conn.refresh_from_db()
    assert (conn.status, conn.last_error) == ("expired", "banksync:login_required")
    record_connection_failure(conn.id, "banksync:outage", today=TODAY)
    conn.refresh_from_db()
    assert conn.status == "error"


def test_record_connection_ok_sets_last_synced_at() -> None:
    conn = _connection("Synthetic Bank A", status="expired")
    now = datetime(2026, 11, 28, 9, 0, tzinfo=UTC)
    record_connection_ok(conn.id, now)
    conn.refresh_from_db()
    assert (conn.status, conn.last_error, conn.last_synced_at) == ("active", "", now)


def test_revoked_connections_are_excluded() -> None:
    _connection("Synthetic Bank A", status="revoked")
    seen: list[int] = []

    def factory(connection: Connection) -> Connector:
        seen.append(connection.id)
        return _healthy()

    result = IngestStage(factory).run(StageContext())
    assert seen == []
    assert result.ok is True


def test_connection_ids_limit_the_run() -> None:
    a, b = _connection("Synthetic Bank A"), _connection("Synthetic Bank B")
    revoked = _connection("Synthetic Bank C", status="revoked")
    seen: list[int] = []

    def factory(connection: Connection) -> Connector:
        seen.append(connection.id)
        return _healthy()

    IngestStage(factory).run(StageContext(connection_ids=(b.id, revoked.id)))
    assert seen == [b.id]
    assert a.id not in seen


def test_registry_picks_the_factory_and_skips_unregistered_types() -> None:
    banksync = _connection("Synthetic Bank A")  # connector_type banksync
    _connection("Synthetic Broker", connector_type="trading212")  # nothing registered
    built: list[int] = []

    def factory(connection: Connection) -> Connector:
        built.append(connection.id)
        return _healthy()

    registry.register("banksync", factory)
    result = IngestStage().run(StageContext())
    assert built == [banksync.id]
    assert result.ok is True
    assert result.counts["connections_ok"] == 1


def test_no_registered_connectors_is_a_quiet_ok() -> None:
    _connection("Synthetic Bank A")
    result = IngestStage().run(StageContext())
    assert result.ok is True
    assert Notification.objects.count() == 0


def test_since_reaches_the_connector() -> None:
    conn = _connection("Synthetic Bank A")
    fake = _healthy()
    IngestStage(lambda _: fake).run(StageContext(since=date(2026, 1, 1)))
    windows = [args for method, args in fake.calls if method == "fetch_transactions"]
    assert windows == [("acc-1", date(2026, 1, 1), timezone.localdate())]
    conn.refresh_from_db()
    assert conn.status == "active"


def test_placeholder_stage_is_an_ok_no_op() -> None:
    result = PlaceholderStage("normalise").run(StageContext())
    assert (result.name, result.ok, dict(result.counts)) == ("normalise", True, {})


def test_sync_stages_follow_the_spec_order() -> None:
    assert [s.name for s in stages.SYNC_STAGES] == [
        "ingest",
        "normalise",
        "balances",
        "valuations",
        "fx",
        "transfers",
        "flow_kind",
        "categorise",
        "refunds",
        "subscriptions",
        "trips",
        "alerts",
    ]
