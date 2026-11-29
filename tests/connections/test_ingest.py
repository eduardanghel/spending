import hashlib
import logging
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest
from django.test import override_settings

from connections.connectors.base import AccountInfo, ConnectorError, RawPayload, SkipAccount
from connections.domain.raw import content_hash
from connections.models import Account, Connection, Institution, RawRecord
from connections.services.ingest import ingest_connection, store_raw
from tests.fakes.connector import FakeConnector

pytestmark = pytest.mark.django_db

TODAY = date(2026, 11, 28)
TARGET = date(2025, 11, 28)
# 10:00 London on TODAY (GMT in November).
FETCHED = datetime(2026, 11, 28, 10, 0, tzinfo=UTC)


def _institution(name: str) -> Institution:
    return Institution.objects.create(name=name, country="GB", connector_type="banksync")


@pytest.fixture
def connection() -> Connection:
    return Connection.objects.create(institution=_institution("Synthetic Bank A"), status="active")


def _txns(
    account_id: str, since: date, until: date, rows: int = 1, at: datetime = FETCHED
) -> RawPayload:
    page = [{"id": f"{account_id}-{since.isoformat()}-{n}"} for n in range(rows)]
    return RawPayload(
        kind=RawRecord.Kind.TRANSACTIONS,
        payload={
            "source": "fake",
            "account_id": account_id,
            "from": since.isoformat(),
            "to": until.isoformat(),
            "pages": [page],
            "cache": [{"fetchedAt": at.isoformat()}],
        },
        fetched_at=at,
        account_external_id=account_id,
    )


def _one_row_per_window(account_id: str, since: date, until: date) -> RawPayload:
    return _txns(account_id, since, until)


def _balance(account_id: str, at: datetime = FETCHED) -> RawPayload:
    return RawPayload(
        kind=RawRecord.Kind.BALANCES,
        payload={"balances": [{"amount": "12.34", "currency": "GBP"}]},
        fetched_at=at,
        account_external_id=account_id,
    )


def _current(external_id: str = "acc-1", name: str = "Synthetic current") -> AccountInfo:
    return AccountInfo(external_id=external_id, name=name, currency="GBP", type="current")


def _records(connection: Connection, kind: str, account: str = "") -> list[RawRecord]:
    return list(
        RawRecord.objects.filter(
            connection=connection, kind=kind, account_external_id=account
        ).order_by("fetched_at", "id")
    )


# store_raw: the "when a read is stored" rule


def _raw(payload: dict[str, Any], at: datetime, account: str = "acc-1") -> RawPayload:
    return RawPayload(
        kind=RawRecord.Kind.BALANCES, payload=payload, fetched_at=at, account_external_id=account
    )


def test_store_raw_fills_hashes_and_account(connection: Connection) -> None:
    payload = {"balances": [{"amount": "1.00"}], "cache": ["x"]}
    assert store_raw(connection, _raw(payload, FETCHED)) is True
    record = RawRecord.objects.get()
    assert record.account_external_id == "acc-1"
    assert record.content_hash == content_hash(payload)
    key = f"acc-1|{record.content_hash}|{FETCHED.isoformat()}"
    expected = hashlib.sha256(key.encode()).hexdigest()
    assert record.hash == expected
    assert record.payload == payload
    assert record.fetched_at == FETCHED


def test_identical_reread_same_day_stores_nothing(connection: Connection) -> None:
    payload = {"balances": [{"amount": "1.00"}]}
    assert store_raw(connection, _raw(payload, FETCHED)) is True
    later = FETCHED + timedelta(hours=5)
    assert store_raw(connection, _raw(payload, later)) is False
    # cache and age don't make a read different
    noisy = {**payload, "cache": [{"hit": True}], "age": [30]}
    assert store_raw(connection, _raw(noisy, later)) is False
    assert RawRecord.objects.count() == 1


def test_identical_ingest_rerun_same_day_stores_nothing(connection: Connection) -> None:
    def fake(at: datetime) -> FakeConnector:
        def windows(account_id: str, since: date, until: date) -> RawPayload:
            return _txns(account_id, since, until, at=at)

        return FakeConnector(
            accounts=[_current()],
            windows={"acc-1": windows},
            balances={"acc-1": _balance("acc-1", at=at)},
        )

    # The first run backfills, so its newest transactions record is an old window.
    first = ingest_connection(connection, fake(FETCHED), today=TODAY, since=None)
    assert first.error is None
    stored = RawRecord.objects.count()
    later = FETCHED + timedelta(hours=3)  # 13:00 London, same day
    second = ingest_connection(connection, fake(later), today=TODAY, since=None)
    assert second.error is None
    assert RawRecord.objects.count() == stored
    assert second.counts.get("raw_stored", 0) == 0
    assert second.counts["raw_unchanged"] == 3  # accounts, one incremental window, balance


def test_identical_read_next_london_day_is_stored(connection: Connection) -> None:
    payload = {"balances": [{"amount": "1.00"}]}
    assert store_raw(connection, _raw(payload, FETCHED)) is True
    assert store_raw(connection, _raw(payload, FETCHED + timedelta(days=1))) is True


def test_same_day_means_the_london_day_not_the_utc_day(connection: Connection) -> None:
    payload = {"balances": [{"amount": "1.00"}]}
    # 23:10 and 00:10 UTC are both 1 July in London (BST): same day, not stored again.
    assert store_raw(connection, _raw(payload, datetime(2026, 6, 30, 23, 10, tzinfo=UTC)))
    assert not store_raw(connection, _raw(payload, datetime(2026, 7, 1, 0, 10, tzinfo=UTC)))
    # 22:50 UTC on 30 June is 23:50 London on 30 June: a different London day.
    assert store_raw(connection, _raw(payload, datetime(2026, 6, 30, 22, 50, tzinfo=UTC)))
    assert RawRecord.objects.count() == 2


def test_same_day_follows_the_configured_time_zone(connection: Connection) -> None:
    payload = {"balances": [{"amount": "1.00"}]}
    # 14:30 and 15:30 UTC on 30 June are one London day, but 15:30 UTC is already
    # 1 July in Tokyo. If Eddie lives in Tokyo, the second read starts a new day.
    first = datetime(2026, 6, 30, 14, 30, tzinfo=UTC)
    second = datetime(2026, 6, 30, 15, 30, tzinfo=UTC)
    with override_settings(TIME_ZONE="Asia/Tokyo"):
        assert store_raw(connection, _raw(payload, first))
        assert store_raw(connection, _raw(payload, second))
    assert RawRecord.objects.count() == 2


def test_the_25_hour_clocks_back_day_is_one_london_day(connection: Connection) -> None:
    payload = {"balances": [{"amount": "1.00"}]}
    # 00:30 BST and 23:30 GMT on 25 October 2026 are 24 hours apart, same London day.
    assert store_raw(connection, _raw(payload, datetime(2026, 10, 24, 23, 30, tzinfo=UTC)))
    assert not store_raw(connection, _raw(payload, datetime(2026, 10, 25, 23, 30, tzinfo=UTC)))


def test_reread_sequence_a_b_a_stores_three(connection: Connection) -> None:
    a = {"balances": [{"amount": "1.00"}]}
    b = {"balances": [{"amount": "2.00"}]}
    assert store_raw(connection, _raw(a, FETCHED)) is True
    assert store_raw(connection, _raw(b, FETCHED + timedelta(minutes=1))) is True
    assert store_raw(connection, _raw(a, FETCHED + timedelta(minutes=2))) is True
    newest = RawRecord.objects.order_by("-fetched_at").first()
    assert newest is not None
    assert newest.payload == a
    assert [r.payload for r in _records(connection, RawRecord.Kind.BALANCES, "acc-1")] == [a, b, a]


def _window(since: str, until: str, rows: list[str]) -> dict[str, Any]:
    return {"from": since, "to": until, "pages": [[{"id": r} for r in rows]]}


def _txn_raw(payload: dict[str, Any], at: datetime, account: str = "acc-1") -> RawPayload:
    return RawPayload(RawRecord.Kind.TRANSACTIONS, payload, at, account)


def test_transactions_compare_within_the_same_window(connection: Connection) -> None:
    recent = _window("2026-11-14", "2026-11-28", ["t1"])
    older = _window("2026-08-16", "2026-11-13", ["t0"])
    assert store_raw(connection, _txn_raw(recent, FETCHED))
    assert store_raw(connection, _txn_raw(older, FETCHED + timedelta(minutes=1)))
    # The newest same-day record is the older window, but this window is unchanged.
    assert not store_raw(connection, _txn_raw(recent, FETCHED + timedelta(hours=2)))
    assert RawRecord.objects.count() == 2


def test_transactions_a_b_a_in_one_window_stores_three(connection: Connection) -> None:
    a = _window("2026-11-14", "2026-11-28", ["t1"])
    b = _window("2026-11-14", "2026-11-28", ["t1", "t2"])
    other = _window("2026-08-16", "2026-11-13", ["t0"])
    assert store_raw(connection, _txn_raw(a, FETCHED))
    assert store_raw(connection, _txn_raw(b, FETCHED + timedelta(minutes=1)))
    assert store_raw(connection, _txn_raw(other, FETCHED + timedelta(minutes=2)))
    assert store_raw(connection, _txn_raw(a, FETCHED + timedelta(minutes=3)))
    window = [
        r.payload
        for r in _records(connection, RawRecord.Kind.TRANSACTIONS, "acc-1")
        if r.payload["from"] == "2026-11-14"
    ]
    assert window == [a, b, a]


def test_the_exact_same_read_is_never_stored_twice(connection: Connection) -> None:
    a = {"window": "newer"}
    b = {"window": "older"}
    assert store_raw(connection, _raw(a, FETCHED))
    assert store_raw(connection, _raw(b, FETCHED))
    # The newest same-day record is b, but this read of a is the one already stored.
    assert store_raw(connection, _raw(a, FETCHED)) is False
    assert RawRecord.objects.count() == 2


def test_same_content_for_another_account_or_kind_is_stored(connection: Connection) -> None:
    payload: dict[str, Any] = {"balances": []}
    # Identical content and fetched_at: the hash includes the account, so both are kept.
    assert store_raw(connection, _raw(payload, FETCHED, account="acc-1"))
    assert store_raw(connection, _raw(payload, FETCHED, account="acc-2"))
    other_kind = RawPayload(RawRecord.Kind.TRANSACTIONS, payload, FETCHED, "acc-1")
    assert store_raw(connection, other_kind)
    assert RawRecord.objects.count() == 3


def test_same_content_for_another_connection_is_stored(connection: Connection) -> None:
    other = Connection.objects.create(institution=_institution("Synthetic Bank B"), status="active")
    payload: dict[str, Any] = {"balances": []}
    assert store_raw(connection, _raw(payload, FETCHED))
    assert store_raw(other, _raw(payload, FETCHED))


# ingest_connection


def test_ingest_stores_raw_and_upserts_accounts(connection: Connection) -> None:
    fake = FakeConnector(
        accounts=[_current("acc-1"), _current("acc-2", "Synthetic second")],
        windows={"acc-1": _one_row_per_window, "acc-2": _one_row_per_window},
        balances={"acc-1": _balance("acc-1"), "acc-2": None},
    )
    outcome = ingest_connection(connection, fake, today=TODAY, since=None)

    assert outcome.error is None
    assert outcome.connection_id == connection.id
    accounts = {a.external_id: a for a in Account.objects.filter(connection=connection)}
    assert set(accounts) == {"acc-1", "acc-2"}
    assert accounts["acc-1"].type == "current"
    assert accounts["acc-1"].is_active is True
    assert accounts["acc-2"].name == "Synthetic second"
    assert accounts["acc-1"].history_start == TARGET

    assert len(_records(connection, RawRecord.Kind.ACCOUNTS)) == 1
    for account_id in ("acc-1", "acc-2"):
        windows = _records(connection, RawRecord.Kind.TRANSACTIONS, account_id)
        assert len(windows) == 5  # one incremental + four 90-day backfill windows
    assert len(_records(connection, RawRecord.Kind.BALANCES, "acc-1")) == 1
    assert _records(connection, RawRecord.Kind.BALANCES, "acc-2") == []
    assert outcome.counts["accounts"] == 2
    assert outcome.counts["windows"] == 10
    assert outcome.counts["raw_stored"] == 1 + 10 + 1
    assert outcome.counts["no_balance"] == 1


def test_ingest_passes_window_dates_to_the_connector(connection: Connection) -> None:
    fake = FakeConnector(accounts=[_current()], windows={"acc-1": _one_row_per_window})
    ingest_connection(connection, fake, today=TODAY, since=None)
    windows = [args for method, args in fake.calls if method == "fetch_transactions"]
    assert windows[0] == ("acc-1", date(2026, 11, 14), TODAY)
    assert windows[1] == ("acc-1", date(2026, 8, 16), date(2026, 11, 13))
    assert windows[-1][1] == TARGET


def test_since_fetches_one_window_and_leaves_history_start(connection: Connection) -> None:
    Account.objects.create(
        connection=connection,
        external_id="acc-1",
        name="Synthetic current",
        type="current",
        currency="GBP",
        history_start=date(2026, 6, 1),
    )
    fake = FakeConnector(accounts=[_current()], windows={"acc-1": _one_row_per_window})
    ingest_connection(connection, fake, today=TODAY, since=date(2024, 1, 1))
    windows = [args for method, args in fake.calls if method == "fetch_transactions"]
    assert windows == [("acc-1", date(2024, 1, 1), TODAY)]
    assert Account.objects.get().history_start == date(2026, 6, 1)


def test_unknown_account_type_is_inactive(
    connection: Connection, caplog: pytest.LogCaptureFixture
) -> None:
    info = AccountInfo("acc-9", "Synthetic odd", "GBP", type=None, raw_type="joint_pot")
    fake = FakeConnector(accounts=[info])
    with caplog.at_level(logging.WARNING, logger="connections.services.ingest"):
        outcome = ingest_connection(connection, fake, today=TODAY, since=None)

    account = Account.objects.get(external_id="acc-9")
    assert account.type == "current"
    assert account.is_active is False
    assert outcome.counts["accounts_unknown_type"] == 1
    assert not [c for c in fake.calls if c[0] in ("fetch_transactions", "fetch_balance")]
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "joint_pot" in warnings[0].getMessage()
    assert "Synthetic odd" not in warnings[0].getMessage()


def test_existing_account_type_is_never_overwritten(connection: Connection) -> None:
    Account.objects.create(
        connection=connection,
        external_id="acc-1",
        name="Old name",
        type="savings",
        currency="GBP",
        is_active=False,
    )
    info = AccountInfo("acc-1", "New name", "EUR", type="card")
    ingest_connection(connection, FakeConnector(accounts=[info]), today=TODAY, since=None)
    account = Account.objects.get()
    assert (account.name, account.currency) == ("New name", "EUR")
    assert (account.type, account.is_active) == ("savings", False)


def test_reactivated_unknown_account_is_fetched_and_keeps_admin_type(
    connection: Connection,
) -> None:
    Account.objects.create(
        connection=connection,
        external_id="acc-1",
        name="Synthetic",
        type="broker",
        currency="GBP",
        is_active=True,
    )
    info = AccountInfo("acc-1", "Synthetic", "GBP", type=None, raw_type="joint_pot")
    fake = FakeConnector(accounts=[info], windows={"acc-1": _one_row_per_window})
    ingest_connection(connection, fake, today=TODAY, since=None)
    account = Account.objects.get()
    assert (account.type, account.is_active) == ("broker", True)
    assert any(c[0] == "fetch_transactions" for c in fake.calls)


def test_account_missing_from_listing_is_not_fetched(connection: Connection) -> None:
    Account.objects.create(
        connection=connection, external_id="gone", name="Gone", type="current", currency="GBP"
    )
    fake = FakeConnector(accounts=[_current()], windows={"acc-1": _one_row_per_window})
    ingest_connection(connection, fake, today=TODAY, since=None)
    assert {c[1][0] for c in fake.calls if c[0] == "fetch_transactions"} == {"acc-1"}


def test_backfill_sets_history_start_per_window(connection: Connection) -> None:
    seen: list[date | None] = []

    def windows(account_id: str, since: date, until: date) -> RawPayload:
        seen.append(Account.objects.get(external_id=account_id).history_start)
        return _txns(account_id, since, until)

    fake = FakeConnector(accounts=[_current()], windows={"acc-1": windows})
    outcome = ingest_connection(connection, fake, today=TODAY, since=None)

    sinces = [args[1] for method, args in fake.calls if method == "fetch_transactions"]
    # Before each backfill window, history_start is the previous backfill window's start.
    assert seen == [None, None, sinces[1], sinces[2], sinces[3]]
    assert Account.objects.get().history_start == TARGET == sinces[4]
    assert outcome.counts.get("history_short", 0) == 0


def test_incremental_window_does_not_move_history_start(connection: Connection) -> None:
    fake = FakeConnector(
        accounts=[_current()],
        windows={"acc-1": _one_row_per_window},
        errors={("transactions", "acc-1", 1): ConnectorError("provider_unavailable")},
    )
    ingest_connection(connection, fake, today=TODAY, since=None)
    assert Account.objects.get().history_start is None


def test_failure_midway_keeps_earlier_windows_progress(connection: Connection) -> None:
    failing = FakeConnector(
        accounts=[_current()],
        windows={"acc-1": _one_row_per_window},
        errors={("transactions", "acc-1", 2): ConnectorError("provider_unavailable", status=503)},
    )
    outcome = ingest_connection(connection, failing, today=TODAY, since=None)

    assert outcome.error is not None
    assert outcome.error.code == "provider_unavailable"
    fetched = [args for method, args in failing.calls if method == "fetch_transactions"]
    assert len(fetched) == 3
    first_backfill_since = fetched[1][1]
    assert len(_records(connection, RawRecord.Kind.TRANSACTIONS, "acc-1")) == 2
    assert Account.objects.get().history_start == first_backfill_since
    assert not any(c[0] == "fetch_balance" for c in failing.calls)

    resumed = FakeConnector(accounts=[_current()], windows={"acc-1": _one_row_per_window})
    again = ingest_connection(connection, resumed, today=TODAY, since=None)
    assert again.error is None
    windows = [args for method, args in resumed.calls if method == "fetch_transactions"]
    assert windows[0] == ("acc-1", date(2026, 11, 14), TODAY)
    assert windows[1][2] == first_backfill_since - timedelta(days=1)
    assert windows[-1][1] == TARGET
    assert len(windows) == 1 + 3
    assert Account.objects.get().history_start == TARGET


def test_empty_backfill_window_stops_backfill_at_target(connection: Connection) -> None:
    def windows(account_id: str, since: date, until: date) -> RawPayload:
        # Rows only in the incremental and the first backfill window.
        rows = 1 if until >= date(2026, 8, 16) else 0
        return _txns(account_id, since, until, rows=rows)

    fake = FakeConnector(
        accounts=[_current()],
        windows={"acc-1": windows},
        balances={"acc-1": _balance("acc-1")},
    )
    outcome = ingest_connection(connection, fake, today=TODAY, since=None)

    assert outcome.error is None
    fetched = [args for method, args in fake.calls if method == "fetch_transactions"]
    assert len(fetched) == 3  # incremental, one full window, one empty window
    assert Account.objects.get().history_start == TARGET
    assert outcome.counts["history_short"] == 1
    assert any(c[0] == "fetch_balance" for c in fake.calls)

    # The next run is incremental only.
    nxt = FakeConnector(accounts=[_current()], windows={"acc-1": windows})
    ingest_connection(connection, nxt, today=TODAY, since=None)
    assert len([c for c in nxt.calls if c[0] == "fetch_transactions"]) == 1


def test_quiet_account_keeps_walking_until_it_finds_rows(connection: Connection) -> None:
    def windows(account_id: str, since: date, until: date) -> RawPayload:
        # Empty incremental, empty first backfill window, rows from the second on.
        return _txns(account_id, since, until, rows=1 if until < date(2026, 8, 16) else 0)

    fake = FakeConnector(accounts=[_current()], windows={"acc-1": windows})
    outcome = ingest_connection(connection, fake, today=TODAY, since=None)

    fetched = [args for method, args in fake.calls if method == "fetch_transactions"]
    assert len(fetched) == 5  # incremental + backfill windows 1 to 4
    assert fetched[-1][1] == TARGET
    assert Account.objects.get().history_start == TARGET
    assert outcome.counts.get("history_short", 0) == 0


def test_account_with_no_rows_at_all_backfills_to_target(connection: Connection) -> None:
    def windows(account_id: str, since: date, until: date) -> RawPayload:
        return _txns(account_id, since, until, rows=0)

    fake = FakeConnector(accounts=[_current()], windows={"acc-1": windows})
    outcome = ingest_connection(connection, fake, today=TODAY, since=None)
    assert len([c for c in fake.calls if c[0] == "fetch_transactions"]) == 5
    assert Account.objects.get().history_start == TARGET
    assert outcome.counts.get("history_short", 0) == 0


def test_rows_from_an_earlier_run_let_an_empty_window_stop_backfill(
    connection: Connection,
) -> None:
    # An earlier run stored a window with rows, then failed before finishing.
    first = FakeConnector(
        accounts=[_current()],
        windows={"acc-1": _one_row_per_window},
        errors={("transactions", "acc-1", 2): ConnectorError("provider_unavailable")},
    )
    ingest_connection(connection, first, today=TODAY, since=None)

    def empty(account_id: str, since: date, until: date) -> RawPayload:
        return _txns(account_id, since, until, rows=0, at=FETCHED + timedelta(hours=1))

    second = FakeConnector(accounts=[_current()], windows={"acc-1": empty})
    outcome = ingest_connection(connection, second, today=TODAY, since=None)
    assert len([c for c in second.calls if c[0] == "fetch_transactions"]) == 2
    assert outcome.counts["history_short"] == 1
    assert Account.objects.get().history_start == TARGET


def test_empty_incremental_window_is_not_history_short(connection: Connection) -> None:
    def windows(account_id: str, since: date, until: date) -> RawPayload:
        return _txns(account_id, since, until, rows=0 if until == TODAY else 1)

    fake = FakeConnector(accounts=[_current()], windows={"acc-1": windows})
    outcome = ingest_connection(connection, fake, today=TODAY, since=None)
    assert outcome.counts.get("history_short", 0) == 0
    assert len([c for c in fake.calls if c[0] == "fetch_transactions"]) == 5


def test_skip_account_counts_not_ready_and_moves_on(connection: Connection) -> None:
    fake = FakeConnector(
        accounts=[_current("acc-1"), _current("acc-2")],
        windows={"acc-1": _one_row_per_window, "acc-2": _one_row_per_window},
        balances={"acc-2": _balance("acc-2")},
        errors={("transactions", "acc-1", 1): SkipAccount("not_ready")},
    )
    outcome = ingest_connection(connection, fake, today=TODAY, since=None)

    assert outcome.error is None
    assert outcome.counts["not_ready"] == 1
    acc1 = Account.objects.get(external_id="acc-1")
    acc2 = Account.objects.get(external_id="acc-2")
    assert acc1.history_start is None
    assert acc2.history_start == TARGET
    assert ("fetch_balance", ("acc-1",)) not in fake.calls
    assert ("fetch_balance", ("acc-2",)) in fake.calls


def test_list_accounts_error_is_returned_not_raised(connection: Connection) -> None:
    fake = FakeConnector(errors={("list_accounts",): ConnectorError("auth_failed", status=401)})
    outcome = ingest_connection(connection, fake, today=TODAY, since=None)
    assert outcome.error is not None
    assert outcome.error.code == "auth_failed"
    assert RawRecord.objects.count() == 0


def test_balance_error_stops_the_connection(connection: Connection) -> None:
    fake = FakeConnector(
        accounts=[_current("acc-1"), _current("acc-2")],
        windows={"acc-1": _one_row_per_window, "acc-2": _one_row_per_window},
        errors={("balance", "acc-1"): ConnectorError("bad_response")},
    )
    outcome = ingest_connection(connection, fake, today=TODAY, since=None)
    assert outcome.error is not None
    assert outcome.error.code == "bad_response"
    assert not any(c[0] == "fetch_transactions" and c[1][0] == "acc-2" for c in fake.calls)
    # acc-1's windows were already committed
    assert Account.objects.get(external_id="acc-1").history_start == TARGET


def test_ingest_never_logs_payload_contents(
    connection: Connection, caplog: pytest.LogCaptureFixture
) -> None:
    canary = "CANARY-MERCHANT-7731"

    def windows(account_id: str, since: date, until: date) -> RawPayload:
        raw = _txns(account_id, since, until)
        raw.payload["pages"][0][0]["merchant"] = canary
        return raw

    fake = FakeConnector(accounts=[_current()], windows={"acc-1": windows})
    with caplog.at_level(logging.DEBUG):
        ingest_connection(connection, fake, today=TODAY, since=None)
    assert canary not in caplog.text
