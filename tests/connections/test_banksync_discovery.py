"""Discovery of BankSync banks, and how the sync's ingest stage wires it in.

Every bank and institution here is synthetic: the code must treat a name it has never
seen like any other (architecture section 6, #91).
"""

import json
import logging
from collections.abc import Iterator
from functools import partial
from pathlib import Path
from typing import Any

import httpx
import pytest
from django.conf import settings
from django.contrib import admin
from django.db import IntegrityError, transaction

from connections.connectors import registry
from connections.connectors.banksync import BankSyncClient
from connections.connectors.base import AccountInfo, ConnectorError
from connections.domain.banksync import connection_status, parse_banks
from connections.models import Connection, Institution, RawRecord
from connections.secrets import SecretStore, get_secret_store
from connections.services import banksync_discovery as discovery
from connections.services.banksync_discovery import discover, prepare_run
from ledger.pipeline import StageContext
from ledger.stages import IngestStage
from notify.models import Notification
from tests.fakes.connector import FakeConnector

pytestmark = pytest.mark.django_db

FIXTURES = Path(__file__).parents[1] / "fixtures" / "banksync"
REF = settings.BANKSYNC_SECRET_REF
KEY = "synthetic-key"


def fx(name: str) -> dict[str, Any]:
    data: dict[str, Any] = json.loads((FIXTURES / f"{name}.json").read_text())
    return data


def bank(
    bank_id: str,
    name: str,
    institution_id: str | None = None,
    *,
    connected: bool = True,
    error_code: str | None = None,
) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "id": bank_id,
        "name": name,
        "source": "synthetic",
        "type": "bank",
        "connectionStatus": {
            "connected": connected,
            "status": "ok" if connected else "error",
            "errorCode": error_code,
            "errorMessage": None,
        },
    }
    if institution_id is not None:
        entry["institutionId"] = institution_id
    return entry


class FakeBankSync:
    """A MockTransport-backed BankSync that serves a bank list and the account fixtures."""

    def __init__(self, banks: list[dict[str, Any]], *, banks_status: int = 200) -> None:
        self.banks = banks
        self.banks_status = banks_status
        self.requests: list[httpx.Request] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        if path == "/v1/banks":
            if self.banks_status != 200:
                return httpx.Response(self.banks_status, json={"success": False})
            return httpx.Response(200, json={"success": True, "data": self.banks})
        if path.endswith("/accounts"):
            return httpx.Response(200, json=fx("accounts"))
        if path.endswith("/transactions"):
            return httpx.Response(200, json=fx("transactions_empty"))
        if path.endswith("/balances"):
            return httpx.Response(200, json=fx("balances"))
        return httpx.Response(404, json={"success": False})

    def client(self, api_key: str = KEY) -> BankSyncClient:
        http = httpx.Client(
            base_url=BankSyncClient.BASE_URL, transport=httpx.MockTransport(self.handler)
        )
        return BankSyncClient(
            http, api_key, requests_per_minute=600, clock=lambda: 0.0, sleep=lambda s: None
        )

    def paths(self) -> list[str]:
        return [r.url.path for r in self.requests]


@pytest.fixture(autouse=True)
def _isolated_registry() -> Iterator[None]:
    saved, saved_runs = dict(registry._FACTORIES), dict(registry._RUN_SETUPS)
    yield
    registry._FACTORIES.clear()
    registry._FACTORIES.update(saved)
    registry._RUN_SETUPS.clear()
    registry._RUN_SETUPS.update(saved_runs)


@pytest.fixture
def store() -> Iterator[SecretStore]:
    """A fresh in-memory store, dropped afterwards so no other test sees the key."""
    get_secret_store.cache_clear()
    yield get_secret_store()
    get_secret_store.cache_clear()


@pytest.fixture
def keyed(store: SecretStore) -> SecretStore:
    store.write(REF, KEY)
    return store


def use(fake: FakeBankSync) -> list[str]:
    """Register BankSync's run setup with a client over `fake`. Returns the keys it was given."""
    keys: list[str] = []

    def build(api_key: str) -> BankSyncClient:
        keys.append(api_key)
        return fake.client(api_key)

    registry.register_run("banksync", partial(prepare_run, build_client=build))
    return keys


def banksync_connection(
    name: str, external_id: str, *, status: str = "active", institution_id: str = ""
) -> Connection:
    institution = Institution.objects.create(
        name=name, country="GB", connector_type="banksync", external_id=institution_id
    )
    return Connection.objects.create(
        institution=institution, status=status, external_id=external_id, secret_ref=REF
    )


# --- schema --------------------------------------------------------------------------------


def test_institution_country_may_be_blank_but_not_malformed() -> None:
    Institution.objects.create(name="Synthetic Blank", country="", connector_type="banksync")
    with pytest.raises(IntegrityError), transaction.atomic():
        Institution.objects.create(name="Synthetic Bad", country="gb", connector_type="banksync")


def test_institution_external_id_is_unique_per_connector_type_when_set() -> None:
    Institution.objects.create(name="Synthetic A", connector_type="banksync", external_id="ins_1")
    Institution.objects.create(name="Synthetic B", connector_type="banksync")
    Institution.objects.create(name="Synthetic C", connector_type="banksync")
    Institution.objects.create(name="Synthetic D", connector_type="file", external_id="ins_1")
    with pytest.raises(IntegrityError), transaction.atomic():
        Institution.objects.create(
            name="Synthetic E", connector_type="banksync", external_id="ins_1"
        )


def test_is_investing_defaults_false_and_the_admin_edits_all_three() -> None:
    inst = Institution.objects.create(name="Synthetic Broker", connector_type="banksync")
    assert inst.is_investing is False
    model_admin = admin.site._registry[Institution]
    for field in ("external_id", "country", "is_investing"):
        assert field in model_admin.list_display
        assert field in model_admin.get_fields(request=None)  # type: ignore[arg-type]
    assert "is_investing" in model_admin.list_filter


# --- parsing -------------------------------------------------------------------------------


def down(code: str | None) -> dict[str, Any]:
    return {"connected": False, "errorCode": code}


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (None, ("active", "")),
        ({"connected": True, "errorCode": None}, ("active", "")),
        (down("SYNTHETIC_OUTAGE"), ("error", "banksync:SYNTHETIC_OUTAGE")),
        (down(None), ("error", "banksync:unknown")),
        (down("reauth_required"), ("expired", "banksync:reauth_required")),
        (down("ITEM_LOGIN_REQUIRED"), ("expired", "banksync:ITEM_LOGIN_REQUIRED")),
        (down("consent_expired"), ("expired", "banksync:consent_expired")),
        (down("bad <script> code"), ("error", "banksync:badscriptcode")),
        (down("X" * 100), ("error", "banksync:" + "X" * 55)),
    ],
)
def test_connection_status_mapping(
    status: dict[str, Any] | None, expected: tuple[str, str]
) -> None:
    assert connection_status(status) == expected
    assert len(connection_status(status)[1]) <= 64


@pytest.mark.parametrize(
    "body",
    [
        {"success": True},
        {"success": True, "data": {}},
        {"success": True, "data": ["bank_001"]},
        {"success": True, "data": [{"name": "Synthetic Bank"}]},
        {"success": True, "data": [{"id": "", "name": "Synthetic Bank"}]},
        {"success": True, "data": [{"id": "bank_001"}]},
        {"success": True, "data": [{"id": "bank_001", "name": "  "}]},
        {"success": True, "data": [{"id": "bank_001", "name": "Synthetic", "institutionId": 7}]},
        {"success": True, "data": [{"id": 1, "name": "Synthetic Bank"}]},
        {"success": True, "data": [{"id": "bank/001", "name": "Synthetic Bank"}]},
        {"success": True, "data": [{"id": "bank_" + "1" * 124, "name": "Synthetic Bank"}]},
    ],
)
def test_bad_bank_list_is_a_bad_response(body: dict[str, Any]) -> None:
    with pytest.raises(ConnectorError) as exc:
        parse_banks(body)
    assert exc.value.code == "bad_response"


# --- discovery -----------------------------------------------------------------------------


def test_unknown_bank_gets_an_institution_and_is_synced(
    keyed: SecretStore, caplog: pytest.LogCaptureFixture
) -> None:
    fake = FakeBankSync([bank("bank_zx9", "Quillmoor Mutual", "ins_zx9")])
    keys = use(fake)

    with caplog.at_level(logging.WARNING):
        result = IngestStage().run(StageContext())

    assert result.ok is True, result.counts
    assert keys == [KEY]
    inst = Institution.objects.get()
    assert (inst.name, inst.country, inst.connector_type, inst.external_id) == (
        "Quillmoor Mutual",
        "",
        "banksync",
        "ins_zx9",
    )
    conn = Connection.objects.get()
    assert (conn.institution_id, conn.external_id, conn.status, conn.secret_ref) == (
        inst.id,
        "bank_zx9",
        "active",
        REF,
    )
    assert conn.last_synced_at is not None
    kinds = set(RawRecord.objects.filter(connection=conn).values_list("kind", flat=True))
    assert kinds == {"accounts", "transactions", "balances"}
    assert result.counts["institutions_created"] == 1
    assert result.counts["connections_created"] == 1
    assert result.counts["connections_ok"] == 1
    assert fake.paths()[0] == "/v1/banks"
    assert all(r.headers["X-API-Key"] == KEY for r in fake.requests)
    assert all(p.startswith("/v1/banks/bank_zx9/") for p in fake.paths()[1:])
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any(str(inst.id) in m and "Quillmoor Mutual" in m for m in warnings)


def test_same_name_different_institution_ids_get_two_institutions() -> None:
    fake = FakeBankSync(
        [
            bank("bank_a", "Synthetic Twin Bank", "ins_a"),
            bank("bank_b", "Synthetic Twin Bank", "ins_b"),
        ]
    )
    result = discover(fake.client(), secret_ref=REF)

    assert result.institutions_created == 2
    assert result.created == 2
    names = dict(Institution.objects.values_list("external_id", "name"))
    assert names == {"ins_a": "Synthetic Twin Bank", "ins_b": "Synthetic Twin Bank (ins_b)"}
    a = Connection.objects.get(external_id="bank_a")
    b = Connection.objects.get(external_id="bank_b")
    assert a.institution.external_id == "ins_a"
    assert b.institution.external_id == "ins_b"
    assert sorted(result.connection_ids) == sorted([a.id, b.id])


def test_blank_id_institution_with_same_name_is_adopted() -> None:
    older = Institution.objects.create(
        name="Synthetic Hand Made", country="GB", connector_type="banksync"
    )
    fake = FakeBankSync([bank("bank_h", "synthetic hand made", "ins_h")])
    result = discover(fake.client(), secret_ref=REF)

    assert result.institutions_created == 0
    older.refresh_from_db()
    assert (older.external_id, older.country, older.name) == ("ins_h", "GB", "Synthetic Hand Made")
    assert Connection.objects.get().institution_id == older.id


def test_adoption_picks_the_lowest_id_and_ignores_other_types() -> None:
    Institution.objects.create(name="SYNTHETIC SHARED", country="GB", connector_type="file")
    first = Institution.objects.create(name="Synthetic Shared", connector_type="banksync")
    Institution.objects.create(name="synthetic shared", connector_type="banksync")
    discover(FakeBankSync([bank("bank_s", "Synthetic Shared", "ins_s")]).client(), secret_ref=REF)
    assert Connection.objects.get().institution_id == first.id


def test_rediscovery_creates_nothing() -> None:
    fake = FakeBankSync([bank("bank_1", "Synthetic One", "ins_1"), bank("bank_2", "Synthetic Two")])
    first = discover(fake.client(), secret_ref=REF)
    counts = (Institution.objects.count(), Connection.objects.count())
    second = discover(fake.client(), secret_ref=REF)

    assert (first.created, first.institutions_created) == (2, 2)
    assert (second.created, second.institutions_created, second.revoked) == (0, 0, 0)
    assert (Institution.objects.count(), Connection.objects.count()) == counts
    assert sorted(second.connection_ids) == sorted(first.connection_ids)


def test_known_institution_id_is_found_whatever_the_name_now_says() -> None:
    inst = Institution.objects.create(
        name="Synthetic Renamed", connector_type="banksync", external_id="ins_r"
    )
    result = discover(
        FakeBankSync([bank("bank_r", "Synthetic New Name", "ins_r")]).client(), secret_ref=REF
    )
    assert result.institutions_created == 0
    assert Connection.objects.get().institution_id == inst.id


def test_missing_institution_id_falls_back_to_name() -> None:
    inst = Institution.objects.create(name="Synthetic No Id", connector_type="banksync")
    result = discover(FakeBankSync([bank("bank_n", "Synthetic No Id")]).client(), secret_ref=REF)
    assert result.institutions_created == 0
    assert Connection.objects.get().institution_id == inst.id
    inst.refresh_from_db()
    assert inst.external_id == ""


def test_taken_name_without_institution_id_gets_bank_id_suffix() -> None:
    Institution.objects.create(
        name="Synthetic Taken", connector_type="banksync", external_id="ins_other"
    )
    result = discover(FakeBankSync([bank("bank_t", "Synthetic Taken")]).client(), secret_ref=REF)
    assert result.institutions_created == 1
    created = Connection.objects.get().institution
    assert (created.name, created.external_id, created.country) == (
        "Synthetic Taken (bank_t)",
        "",
        "",
    )


def test_suffixed_name_is_cut_to_fit() -> None:
    long_name = "Synthetic " + "L" * 90  # exactly 100, the max
    Institution.objects.create(name=long_name, connector_type="file")
    discover(FakeBankSync([bank("bank_l", long_name, "ins_long")]).client(), secret_ref=REF)
    created = Connection.objects.get().institution
    assert len(created.name) == 100
    assert created.name.endswith(" (ins_long)")
    assert created.name.startswith("Synthetic LLL")


def test_disconnected_bank_marks_error_with_code() -> None:
    fake = FakeBankSync(
        [
            bank("bank_e", "Synthetic Down", "ins_e", connected=False, error_code="SYNTH_DOWN"),
            bank("bank_x", "Lapsed", "ins_x", connected=False, error_code="reauth_required"),
        ]
    )
    result = discover(fake.client(), secret_ref=REF)

    down = Connection.objects.get(external_id="bank_e")
    lapsed = Connection.objects.get(external_id="bank_x")
    assert (down.status, down.last_error) == ("error", "banksync:SYNTH_DOWN")
    assert (lapsed.status, lapsed.last_error) == ("expired", "banksync:reauth_required")
    assert result.unavailable == {
        down.id: ("error", "banksync:SYNTH_DOWN"),
        lapsed.id: ("expired", "banksync:reauth_required"),
    }


def test_disconnected_bank_is_not_ingested_and_is_a_failure(keyed: SecretStore) -> None:
    fake = FakeBankSync(
        [
            bank("bank_x", "Lapsed", "ins_x", connected=False, error_code="reauth_required"),
            bank("bank_ok", "Synthetic Fine", "ins_ok"),
        ]
    )
    use(fake)
    result = IngestStage().run(StageContext())

    lapsed = Connection.objects.get(external_id="bank_x")
    fine = Connection.objects.get(external_id="bank_ok")
    assert result.ok is False
    assert result.counts["connections_failed"] == 1
    assert result.counts["connections_ok"] == 1
    assert (lapsed.status, lapsed.last_error) == ("expired", "banksync:reauth_required")
    assert not any(p.startswith("/v1/banks/bank_x") for p in fake.paths())
    assert not RawRecord.objects.filter(connection=lapsed).exists()
    note = Notification.objects.get()
    assert note.payload["code"] == "banksync:reauth_required"
    assert note.payload["connection_id"] == lapsed.id
    assert fine.status == "active"


def test_reconnected_bank_becomes_active_and_is_ingested(keyed: SecretStore) -> None:
    conn = banksync_connection("Synthetic Back", "bank_back", status="expired", institution_id="i")
    Connection.objects.filter(id=conn.id).update(last_error="banksync:reauth_required")
    use(FakeBankSync([bank("bank_back", "Synthetic Back", "i")]))
    result = IngestStage().run(StageContext())
    conn.refresh_from_db()
    assert result.ok is True
    assert (conn.status, conn.last_error) == ("active", "")
    assert RawRecord.objects.filter(connection=conn, kind="accounts").exists()


def test_missing_bank_is_revoked_then_restored() -> None:
    both = [bank("bank_1", "Synthetic One", "ins_1"), bank("bank_2", "Synthetic Two", "ins_2")]
    discover(FakeBankSync(both).client(), secret_ref=REF)
    hand_made = Connection.objects.create(
        institution=Institution.objects.get(external_id="ins_1"), status="active"
    )

    before = Connection.objects.get(external_id="bank_2").updated_at
    gone = discover(FakeBankSync(both[:1]).client(), secret_ref=REF)
    two = Connection.objects.get(external_id="bank_2")
    assert gone.revoked == 1
    assert two.status == "revoked"
    assert two.id not in gone.connection_ids
    hand_made.refresh_from_db()
    assert hand_made.status == "active"  # a blank external_id is never revoked
    assert two.updated_at > before

    back = discover(FakeBankSync(both).client(), secret_ref=REF)
    two.refresh_from_db()
    assert (back.revoked, back.created) == (0, 0)
    assert two.status == "active"
    assert two.id in back.connection_ids
    assert Connection.objects.count() == 3


def test_discovery_error_fails_every_banksync_connection(keyed: SecretStore) -> None:
    a = banksync_connection("Synthetic A", "bank_a")
    b = banksync_connection("Synthetic B", "bank_b")
    gone = banksync_connection("Synthetic C", "bank_c", status="revoked")
    fake = FakeBankSync([], banks_status=401)
    use(fake)

    result = IngestStage().run(StageContext())

    assert result.ok is False
    assert result.counts["connections_failed"] == 2
    assert result.counts["failed_auth_failed"] == 2
    assert fake.paths() == ["/v1/banks"]
    for conn in (a, b):
        conn.refresh_from_db()
        assert (conn.status, conn.last_error) == ("error", "auth_failed")
    gone.refresh_from_db()
    assert gone.status == "revoked"
    assert not RawRecord.objects.exists()


def test_discovery_error_with_no_connections_is_still_not_ok(keyed: SecretStore) -> None:
    use(FakeBankSync([], banks_status=401))
    result = IngestStage().run(StageContext())
    assert result.ok is False
    assert result.counts["discovery_failed"] == 1


def test_missing_key_skips_cleanly(store: SecretStore, caplog: pytest.LogCaptureFixture) -> None:
    conn = banksync_connection("Synthetic Untouched", "bank_u", status="error")
    before = Connection.objects.values().get(id=conn.id)
    broker = Institution.objects.create(name="Synthetic File", country="GB", connector_type="file")
    other = Connection.objects.create(institution=broker, status="active")
    registry.register(
        "file", lambda _: FakeConnector(accounts=[AccountInfo("f-1", "Synth", "GBP", "current")])
    )
    built: list[str] = []

    def build(api_key: str) -> BankSyncClient:
        built.append(api_key)
        raise AssertionError("no client without a key")

    registry.register_run("banksync", partial(prepare_run, build_client=build))

    with caplog.at_level(logging.WARNING):
        result = IngestStage().run(StageContext())

    assert result.ok is True
    assert result.counts["skipped_unconfigured"] == 1
    assert result.counts["connections_ok"] == 1
    assert built == []
    assert Connection.objects.values().get(id=conn.id) == before
    assert Connection.objects.get(id=other.id).last_synced_at is not None
    warnings = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
    assert warnings == ["BankSync not configured"]


def test_explicit_connection_ids_skip_discovery(keyed: SecretStore) -> None:
    conn = banksync_connection("Synthetic Chosen", "bank_c")
    banksync_connection("Synthetic Other", "bank_o")
    fake = FakeBankSync([])
    keys = use(fake)

    result = IngestStage().run(StageContext(connection_ids=(conn.id,)))

    assert result.ok is True, result.counts
    assert keys == [KEY]
    assert "/v1/banks" not in fake.paths()
    assert fake.paths()[0] == "/v1/banks/bank_c/accounts"
    assert all(p.startswith("/v1/banks/bank_c/") for p in fake.paths())
    assert Connection.objects.get(external_id="bank_o").status == "active"
    assert result.counts["connections_ok"] == 1


def test_one_client_is_shared_by_every_connection(keyed: SecretStore) -> None:
    fake = FakeBankSync([bank("bank_1", "Synthetic One", "i1"), bank("bank_2", "Synthetic Two")])
    keys = use(fake)
    result = IngestStage().run(StageContext())
    assert result.counts["connections_ok"] == 2
    assert keys == [KEY]


def test_explicit_factory_reads_no_key_and_runs_no_discovery(keyed: SecretStore) -> None:
    conn = banksync_connection("Synthetic Explicit", "bank_e")
    called: list[bool] = []

    def setup(*, all_connections: bool) -> registry.RunPlan:
        called.append(all_connections)
        raise AssertionError("must not run")

    registry.register_run("banksync", setup)
    fake = FakeConnector(accounts=[AccountInfo("a", "Synth", "GBP", "current")])
    result = IngestStage(lambda _: fake).run(StageContext())
    assert called == []
    assert result.ok is True
    conn.refresh_from_db()
    assert conn.status == "active"


def test_banksync_has_a_run_setup_by_default() -> None:
    assert "banksync" in registry._RUN_SETUPS
    with pytest.raises(KeyError):
        registry.get_factory("banksync")


def test_a_registered_factory_takes_precedence_over_the_run_setup(keyed: SecretStore) -> None:
    banksync_connection("Synthetic Plain", "bank_p")
    use(fake := FakeBankSync([]))
    registry.register(
        "banksync", lambda _: FakeConnector(accounts=[AccountInfo("a", "S", "GBP", "current")])
    )
    result = IngestStage().run(StageContext())
    assert fake.requests == []
    assert result.counts["connections_ok"] == 1


def test_banksync_connection_without_an_external_id_is_skipped_not_failed(
    keyed: SecretStore, caplog: pytest.LogCaptureFixture
) -> None:
    legacy = banksync_connection("Synthetic Legacy", "")
    use(FakeBankSync([bank("bank_ok", "Synthetic Fine", "ins_ok")]))

    with caplog.at_level(logging.WARNING):
        result = IngestStage().run(StageContext())

    assert result.ok is True, result.counts
    assert result.counts["skipped_no_external_id"] == 1
    assert result.counts["connections_ok"] == 1
    assert result.counts.get("connections_failed", 0) == 0
    legacy.refresh_from_db()
    assert (legacy.status, legacy.last_error) == ("active", "")
    assert not RawRecord.objects.filter(connection=legacy).exists()
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert [m for m in warnings if str(legacy.id) in m and "external_id" in m]


def test_a_failing_run_setup_is_counted_by_code() -> None:
    def boom(*, all_connections: bool) -> registry.RunPlan:
        raise RuntimeError("synthetic")

    registry.register_run("banksync", boom)
    banksync_connection("Synthetic A", "bank_a")
    result = IngestStage().run(StageContext())
    assert result.ok is False
    assert result.counts["setup_failed"] == 1
    assert result.counts["failed_internal_error"] == 1


# --- taken names and empty lists -----------------------------------------------------------


def test_taken_suffixed_name_gets_a_counter() -> None:
    Institution.objects.create(name="Bank", connector_type="banksync", external_id="inst-0")
    Institution.objects.create(
        name="Bank (inst-1)", connector_type="banksync", external_id="inst-9"
    )
    Institution.objects.create(name="Bank (inst-2)", connector_type="file")

    result = discover(
        FakeBankSync([bank("b1", "Bank", "inst-1"), bank("b2", "Bank", "inst-2")]).client(),
        secret_ref=REF,
    )

    assert result.institutions_created == 2
    assert Connection.objects.get(external_id="b1").institution.name == "Bank (2)"
    assert Connection.objects.get(external_id="b2").institution.name == "Bank (3)"


def test_counter_name_respects_length_limit() -> None:
    long_name = "L" * 100
    Institution.objects.create(name=long_name, connector_type="file")
    Institution.objects.create(name=long_name[:89] + " (ins_long)", connector_type="file")

    discover(FakeBankSync([bank("bank_l", long_name, "ins_long")]).client(), secret_ref=REF)

    created = Connection.objects.get().institution
    assert len(created.name) == 100
    assert created.name == "L" * 96 + " (2)"


def test_every_name_taken_fails_only_that_bank(monkeypatch: pytest.MonkeyPatch) -> None:
    Institution.objects.create(name="Taken", connector_type="file")
    real = discovery._free_name

    def exhausted(base: str, suffix: str) -> str:
        if base == "Taken":
            raise discovery.NameTaken(base)
        return real(base, suffix)

    monkeypatch.setattr(discovery, "_free_name", exhausted)
    result = discover(
        FakeBankSync([bank("b1", "Taken", "i1"), bank("b2", "Fine", "i2")]).client(),
        secret_ref=REF,
    )

    assert result.name_taken == 1
    assert not Connection.objects.filter(external_id="b1").exists()
    assert Connection.objects.get(external_id="b2").institution.name == "Fine"
    assert result.connection_ids == [Connection.objects.get(external_id="b2").id]


def fill_names(base: str, suffix: str, last: int) -> None:
    """Take base, base + suffix and base + " (2)" ... " (last)" with non-BankSync rows."""
    names = [base, base + suffix, *(f"{base} ({n})" for n in range(2, last + 1))]
    Institution.objects.bulk_create(Institution(name=n, connector_type="file") for n in names)


def test_the_last_counter_name_is_still_used() -> None:
    fill_names("Full", " (i1)", 98)

    result = discover(FakeBankSync([bank("b1", "Full", "i1")]).client(), secret_ref=REF)

    assert (result.name_taken, result.institutions_created) == (0, 1)
    assert Connection.objects.get(external_id="b1").institution.name == "Full (99)"


def test_no_name_left_after_99_skips_only_that_bank() -> None:
    fill_names("Full", " (i1)", 99)
    before = Institution.objects.count()

    result = discover(
        FakeBankSync([bank("b1", "Full", "i1"), bank("b2", "Fine", "i2")]).client(),
        secret_ref=REF,
    )

    assert result.name_taken == 1
    assert not Institution.objects.filter(name="Full (100)").exists()
    assert not Connection.objects.filter(external_id="b1").exists()
    assert Institution.objects.count() == before + 1  # only Fine's
    assert result.connection_ids == [Connection.objects.get(external_id="b2").id]


def test_name_taken_is_counted_by_the_run_setup(keyed: SecretStore) -> None:
    fill_names("Full", " (i1)", 99)
    fake = FakeBankSync([bank("b1", "Full", "i1"), bank("b2", "Fine", "i2")])

    plan = prepare_run(all_connections=True, build_client=fake.client)

    assert plan.error is None
    assert plan.counts["name_taken"] == 1
    assert plan.counts["connections_created"] == 1


def test_run_setup_has_no_name_taken_count_when_every_name_fits(keyed: SecretStore) -> None:
    plan = prepare_run(
        all_connections=True, build_client=FakeBankSync([bank("b1", "Fine", "i1")]).client
    )

    assert "name_taken" not in plan.counts


def test_empty_bank_list_revokes_nothing(
    keyed: SecretStore, caplog: pytest.LogCaptureFixture
) -> None:
    one = banksync_connection("One", "b1", institution_id="i1")
    two = banksync_connection("Two", "b2", institution_id="i2")

    with caplog.at_level(logging.WARNING):
        plan = prepare_run(
            all_connections=True, build_client=lambda key: FakeBankSync([]).client(key)
        )

    assert plan.error is None
    assert plan.counts["empty_bank_list"] == 1
    assert plan.factory is not None
    assert [plan.factory(c).__class__.__name__ for c in (one, two)] == ["BankSyncConnector"] * 2
    for conn in (one, two):
        conn.refresh_from_db()
        assert conn.status == "active"
    assert any("no banks" in r.getMessage() for r in caplog.records)
