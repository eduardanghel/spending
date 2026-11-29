import logging
from datetime import UTC, date, datetime
from itertools import count
from typing import Any

import pytest
from django.test import override_settings

from connections.connectors.base import RawPayload
from connections.models import Account, BalanceSnapshot, Connection, Institution, RawRecord
from connections.services.ingest import store_raw
from ledger.pipeline import StageContext
from ledger.services import balances as balances_module
from ledger.services import failures
from ledger.services.balances import snapshot_balances
from ledger.stages import BalancesStage
from notify.models import Notification
from ops import stages

pytestmark = pytest.mark.django_db

TODAY = date(2026, 11, 28)
_seq = count()


def _connection() -> Connection:
    n = next(_seq)
    institution = Institution.objects.create(
        name=f"Synthetic Bank {n}", country="GB", connector_type="banksync"
    )
    return Connection.objects.create(institution=institution, status="active")


def _account(
    connection: Connection, ext: str = "acc_1", currency: str = "GBP", type_: str = "current"
) -> Account:
    return Account.objects.create(
        connection=connection, external_id=ext, name="Synthetic", type=type_, currency=currency
    )


def _payload(account_ext: str, **body: Any) -> dict[str, Any]:
    base: dict[str, Any] = {"amount": "100.00", "currency": "GBP"}
    base.update(body)
    return {
        "source": "banksync",
        "bank_id": "bank_1",
        "account_id": account_ext,
        "body": {k: v for k, v in base.items() if v is not ...},
    }


def _store(
    connection: Connection,
    fetched_at: datetime,
    *,
    account_ext: str = "acc_1",
    **body: Any,
) -> None:
    payload = _payload(account_ext, **body)
    payload["content_hash"] = str(sorted(payload["body"].items()))
    assert store_raw(
        connection,
        RawPayload(
            kind=RawRecord.Kind.BALANCES,
            payload=payload,
            fetched_at=fetched_at,
            account_external_id=account_ext,
        ),
    )


def _run(**ctx: Any) -> dict[str, int]:
    return dict(snapshot_balances(StageContext(**ctx), today=TODAY).counts)


def _at(day: int, hour: int = 8, month: int = 11) -> datetime:
    return datetime(2026, month, day, hour, 0, tzinfo=UTC)


def test_card_balance_is_negative() -> None:
    conn = _connection()
    card = _account(conn, "card_1", type_="card")
    loan = _account(conn, "loan_1", type_="loan")
    current = _account(conn, "cur_1")
    _store(conn, _at(20), account_ext="card_1", amount="250.00")
    _store(conn, _at(20), account_ext="loan_1", amount="-9000.00")  # already negative
    _store(conn, _at(20), account_ext="cur_1", amount="-40.00")  # an overdraft stays as is
    counts = _run()
    assert counts["snapshots"] == 3
    assert BalanceSnapshot.objects.get(account=card).amount == -25000
    assert BalanceSnapshot.objects.get(account=loan).amount == -900000
    assert BalanceSnapshot.objects.get(account=current).amount == -4000


def test_newest_record_of_the_day_wins() -> None:
    conn = _connection()
    acc = _account(conn)
    # The newer read is stored first, so it has the lower id: the order is fetched_at.
    _store(conn, _at(20, 18), amount="300.00", balanceAsOf="2026-11-20")
    _store(conn, _at(20, 9), amount="100.00", balanceAsOf="2026-11-20")
    assert RawRecord.objects.order_by("id").first().fetched_at == _at(20, 18)  # type: ignore[union-attr]
    counts = _run()
    assert counts["records"] == 2
    snap = BalanceSnapshot.objects.get(account=acc)
    assert (snap.as_of, snap.amount) == (date(2026, 11, 20), 30000)


def test_unchanged_balance_still_gets_a_daily_snapshot() -> None:
    conn = _connection()
    acc = _account(conn)
    _store(conn, _at(20), amount="100.00")  # no balanceAsOf or retrievedAt
    _store(conn, _at(21), amount="100.00")
    assert RawRecord.objects.filter(kind=RawRecord.Kind.BALANCES).count() == 2
    _run()
    snaps = BalanceSnapshot.objects.filter(account=acc).order_by("as_of")
    assert [(s.as_of, s.amount) for s in snaps] == [
        (date(2026, 11, 20), 10000),
        (date(2026, 11, 21), 10000),
    ]


def _converted(snap: BalanceSnapshot) -> tuple[int | None, str]:
    return snap.amount_reporting, snap.reporting_currency


def test_eur_snapshot_waits_for_fx() -> None:
    conn = _connection()
    eur = _account(conn, "eur_1", currency="EUR")
    gbp = _account(conn, "gbp_1")
    _store(conn, _at(20), account_ext="eur_1", amount="10.00", currency="EUR")
    _store(conn, _at(20), account_ext="gbp_1", amount="10.00")
    _run()
    e, g = BalanceSnapshot.objects.get(account=eur), BalanceSnapshot.objects.get(account=gbp)
    assert (e.amount, e.currency, *_converted(e)) == (1000, "EUR", None, "")
    assert (g.amount, *_converted(g)) == (1000, 1000, "GBP")


@override_settings(REPORTING_CURRENCY="EUR")
def test_snapshot_in_another_reporting_currency_converts_at_once() -> None:
    conn = _connection()
    eur = _account(conn, "eur_1", currency="EUR")
    gbp = _account(conn, "gbp_1")
    _store(conn, _at(20), account_ext="eur_1", amount="10.00", currency="EUR")
    _store(conn, _at(20), account_ext="gbp_1", amount="10.00")
    _run()
    e, g = BalanceSnapshot.objects.get(account=eur), BalanceSnapshot.objects.get(account=gbp)
    assert _converted(e) == (1000, "EUR")
    assert _converted(g) == (None, "")  # GBP is foreign now, so it waits for FX


def test_changed_amount_resets_a_stale_conversion() -> None:
    conn = _connection()
    eur = _account(conn, "eur_1", currency="EUR")
    _store(conn, _at(20, 9), account_ext="eur_1", amount="10.00", currency="EUR")
    _run()
    BalanceSnapshot.objects.filter(account=eur).update(
        amount_reporting=850, reporting_currency="GBP"
    )
    _store(conn, _at(20, 18), account_ext="eur_1", amount="12.00", currency="EUR")
    _run(since=date(2026, 11, 1))
    snap = BalanceSnapshot.objects.get(account=eur)
    assert (snap.amount, *_converted(snap)) == (1200, None, "")


def test_unchanged_read_keeps_the_fx_conversion() -> None:
    conn = _connection()
    eur = _account(conn, "eur_1", currency="EUR")
    _store(conn, _at(20), account_ext="eur_1", amount="10.00", currency="EUR")
    _run()
    BalanceSnapshot.objects.filter(account=eur).update(
        amount_reporting=850, reporting_currency="GBP"
    )
    assert _run(since=date(2026, 11, 1))["records"] == 1
    assert _converted(BalanceSnapshot.objects.get(account=eur)) == (850, "GBP")


def test_conversion_into_an_old_reporting_currency_is_dropped() -> None:
    conn = _connection()
    eur = _account(conn, "eur_1", currency="EUR")
    _store(conn, _at(20), account_ext="eur_1", amount="10.00", currency="EUR")
    _run()
    BalanceSnapshot.objects.filter(account=eur).update(
        amount_reporting=850, reporting_currency="GBP"
    )
    with override_settings(REPORTING_CURRENCY="USD"):
        _run(since=date(2026, 11, 1))
    assert _converted(BalanceSnapshot.objects.get(account=eur)) == (None, "")


@override_settings(TIME_ZONE="Asia/Tokyo")
def test_snapshot_day_follows_the_configured_time_zone() -> None:
    conn = _connection()
    acc = _account(conn)
    _store(conn, datetime(2026, 11, 20, 16, 0, tzinfo=UTC))  # 01:00 on the 21st in Tokyo
    _run()
    assert BalanceSnapshot.objects.get(account=acc).as_of == date(2026, 11, 21)


def test_currency_falls_back_to_the_account() -> None:
    conn = _connection()
    acc = _account(conn, "eur_1", currency="EUR")
    _store(conn, _at(20), account_ext="eur_1", amount="10.00", currency=None)
    _run()
    assert BalanceSnapshot.objects.get(account=acc).currency == "EUR"


def test_no_amount_and_no_account_are_counted_and_marked() -> None:
    conn = _connection()
    _account(conn)
    _store(conn, _at(20), amount=None)
    _store(conn, _at(20), account_ext="ghost", amount="5.00")
    counts = _run()
    assert (counts["no_amount"], counts["no_account"], counts["snapshots"]) == (1, 1, 0)
    assert not RawRecord.objects.filter(normalised_at__isnull=True).exists()
    assert not BalanceSnapshot.objects.exists()


def test_bad_balance_is_rejected_once_per_connection(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn = _connection()
    _account(conn, "a1")
    _account(conn, "a2")
    _store(conn, _at(20), account_ext="a1", amount="1.234")
    _store(conn, _at(20), account_ext="a2", amount="bad")
    calls: list[tuple[int, str]] = []
    real = failures.record_connection_failure

    def spy(connection_id: int, code: str, **kw: Any) -> None:
        calls.append((connection_id, code))
        real(connection_id, code, **kw)

    monkeypatch.setattr(balances_module, "record_connection_failure", spy)
    with caplog.at_level(logging.INFO):
        result = snapshot_balances(StageContext(), today=TODAY)
    assert not result.ok
    assert result.counts["rejected_bad_balance"] == 2
    assert calls == [(conn.id, "balances:bad_balance")]
    assert not RawRecord.objects.filter(normalised_at__isnull=True).exists()
    assert "rejected: bad_balance" in caplog.text
    assert "1.234" not in caplog.text
    assert Notification.objects.filter(dedupe_key__startswith=f"sync_issue:{conn.id}:").count() == 1


def test_connection_ids_limit_the_records_processed() -> None:
    one, two = _connection(), _connection()
    a1, a2 = _account(one), _account(two)
    _store(one, _at(20))
    _store(two, _at(20))
    counts = _run(connection_ids=[one.id])
    assert counts["records"] == 1
    assert BalanceSnapshot.objects.filter(account=a1).exists()
    assert not BalanceSnapshot.objects.filter(account=a2).exists()
    assert RawRecord.objects.get(connection=two).normalised_at is None


def test_rerun_is_idempotent() -> None:
    conn = _connection()
    acc = _account(conn)
    _store(conn, _at(20, 9), amount="100.00")
    _store(conn, _at(20, 18), amount="150.00")
    _run()
    first = list(BalanceSnapshot.objects.values_list("as_of", "amount"))
    again = _run()
    assert again["records"] == 0
    windowed = _run(since=date(2026, 11, 1))
    assert windowed["records"] == 2
    assert list(BalanceSnapshot.objects.values_list("as_of", "amount")) == first
    assert BalanceSnapshot.objects.filter(account=acc).count() == 1


def test_stage_wraps_snapshot_balances() -> None:
    conn = _connection()
    _account(conn)
    _store(conn, _at(20))
    result = BalancesStage().run(StageContext())
    assert (result.name, result.ok, result.counts["snapshots"]) == ("balances", True, 1)
    assert isinstance(stages.SYNC_STAGES[2], BalancesStage)
