import hashlib
from collections.abc import Callable
from datetime import UTC, date, datetime
from decimal import Decimal
from itertools import count
from pathlib import Path
from typing import Any

import pytest

from connections.domain.raw import file_payload
from connections.domain.statements import (
    Rejected,
    Statement,
    StatementAccount,
    StatementBalance,
    StatementRow,
    statement_account_id,
)
from connections.models import Account, BalanceSnapshot, Connection, Institution, RawRecord
from ledger.models import Transaction
from ledger.pipeline import NormaliseError, StageContext
from ledger.services import failures
from ledger.services import normalise as normalise_module
from ledger.services.normalise import normalise

pytestmark = pytest.mark.django_db

TODAY = date(2026, 11, 28)
NOW = datetime(2026, 11, 15, 12, 0, tzinfo=UTC)
STATEMENT = (Path(__file__).parents[1] / "fixtures" / "mt940" / "statement.mt940").read_bytes()
ACCOUNT_ID = statement_account_id("mt940", "CH9300762011623852957")
_seq = count()

# Two identical fees on one day and no bank references, so only `occurrence` tells
# them apart.
NO_REFERENCES = (
    b":20:STMT2610B\r\n"
    b":25:CH9300762011623852957\r\n"
    b":28C:11/1\r\n"
    b":60F:C261001CHF100,00\r\n"
    b":61:2610051005D5,00NCHGNONREF\r\n"
    b"PACKAGE FEE\r\n"
    b":61:2610051005D5,00NCHGNONREF\r\n"
    b"PACKAGE FEE\r\n"
    b":62F:C261005CHF90,00\r\n"
)


def _connection(connector_type: str = "file") -> Connection:
    n = next(_seq)
    institution = Institution.objects.create(
        name=f"Synthetic Statements {n}", country="CH", connector_type=connector_type
    )
    return Connection.objects.create(institution=institution, status="active")


def _account(connection: Connection, type_: str = "current") -> Account:
    return Account.objects.create(
        connection=connection,
        external_id=ACCOUNT_ID,
        name="Account …2957",
        type=type_,
        currency="CHF",
    )


def _record(
    connection: Connection,
    data: bytes = STATEMENT,
    *,
    fetched_at: datetime = NOW,
    format: str = "mt940",
    since: date = date(2026, 10, 2),
    until: date = date(2026, 10, 31),
) -> RawRecord:
    payload = file_payload(
        format=format, filename="october.sta", data=data, since=since, until=until
    )
    return RawRecord.objects.create(
        connection=connection,
        kind=RawRecord.Kind.FILE,
        payload=payload,
        fetched_at=fetched_at,
        account_external_id="",
        content_hash=payload["sha256"],
        hash=hashlib.sha256(f"file{next(_seq)}".encode()).hexdigest(),
    )


def _run(**ctx: Any) -> dict[str, int]:
    return dict(normalise(StageContext(**ctx), today=TODAY).counts)


def _rows(account: Account) -> list[tuple[int, str | None, int, str, str]]:
    txns = Transaction.objects.filter(account=account).order_by("booked_on", "id")
    return [(t.id, t.external_id, t.amount, t.dedupe_hash, t.status) for t in txns]


def test_file_record_makes_rows_and_snapshot() -> None:
    conn = _connection()
    acc = _account(conn)
    rec = _record(conn)

    counts = _run()

    txns = list(Transaction.objects.filter(account=acc).order_by("booked_on"))
    assert [(t.external_id, t.amount, t.currency) for t in txns] == [
        ("REF0001", 250000, "CHF"),
        ("REF0002", -4550, "CHF"),
        ("REF0003", -30000, "CHF"),
        ("REF0004", -500, "CHF"),
        ("REF0005", 35, "CHF"),
    ]
    assert all(t.status == Transaction.Status.BOOKED for t in txns)
    assert all(t.value_on is not None and t.value_on == t.booked_on for t in txns)
    assert [t.flow_hint for t in txns] == ["transfer", "", "transfer", "fee", "interest"]
    snapshots = list(BalanceSnapshot.objects.filter(account=acc))
    assert [(s.as_of, s.amount, s.currency) for s in snapshots] == [
        (date(2026, 10, 31), 314985, "CHF")
    ]
    assert counts["records"] == counts["file_records"] == 1
    assert counts["upserted"] == 5
    assert counts["balances"] == 1
    assert "too_old" not in counts  # counted only when a row is dropped
    rec.refresh_from_db()
    assert rec.normalised_at is not None


def test_card_closing_balance_is_negated_like_balance_reads() -> None:
    conn = _connection()
    acc = _account(conn, type_="card")
    _record(conn)
    _run()
    assert BalanceSnapshot.objects.get(account=acc).amount == -314985


def test_file_rows_older_than_target_skipped() -> None:
    conn = _connection()
    acc = _account(conn)
    _record(conn, fetched_at=datetime(2027, 12, 1, 12, 0, tzinfo=UTC))

    counts = _run()

    assert Transaction.objects.filter(account=acc).count() == 0
    assert counts["too_old"] == 5
    assert counts["upserted"] == 0
    assert BalanceSnapshot.objects.get(account=acc).amount == 314985
    assert counts["balances"] == 1


def test_too_old_uses_the_local_day_of_the_fetch() -> None:
    # 23:30 UTC on 15 October 2027 is already the 16th in London, so the target is
    # 16 October 2026 and the row booked on the 15th is too old. The UTC day would
    # have kept it.
    conn = _connection()
    acc = _account(conn)
    _record(conn, fetched_at=datetime(2027, 10, 15, 23, 30, tzinfo=UTC))

    counts = _run()

    kept = Transaction.objects.filter(account=acc).values_list("external_id", flat=True)
    assert list(kept) == ["REF0005"]
    assert counts["too_old"] == 4


def test_since_rerun_changes_nothing() -> None:
    conn = _connection()
    acc = _account(conn)
    _record(conn)
    _run()
    before = _rows(acc)
    snapshot = BalanceSnapshot.objects.get(account=acc)

    counts = _run(since=date(2026, 10, 1))

    assert counts["records"] == 1
    assert counts["changed"] == 0
    assert _rows(acc) == before
    assert len(before) == 5
    again = BalanceSnapshot.objects.get(account=acc)
    assert (again.id, again.amount) == (snapshot.id, snapshot.amount)


def test_rows_without_a_reference_are_kept_apart_by_occurrence() -> None:
    conn = _connection()
    acc = _account(conn)
    _record(conn, NO_REFERENCES, since=date(2026, 10, 5), until=date(2026, 10, 5))
    _run()
    first = _rows(acc)
    assert [(ext, amount) for _, ext, amount, _, _ in first] == [(None, -500), (None, -500)]
    assert first[0][3] != first[1][3]

    _run(since=date(2026, 10, 1))
    assert _rows(acc) == first


def test_file_record_for_an_unknown_account_is_counted_and_done() -> None:
    conn = _connection()
    rec = _record(conn)

    counts = _run()

    assert counts["no_account"] == 1
    assert Transaction.objects.count() == 0
    assert BalanceSnapshot.objects.count() == 0
    rec.refresh_from_db()
    assert rec.normalised_at is not None


def test_file_record_with_an_unknown_format_raises() -> None:
    conn = _connection()
    _account(conn)
    rec = _record(conn, format="not-a-format")
    with pytest.raises(NormaliseError, match=str(rec.id)):
        _run()


def test_file_record_that_no_longer_parses_raises() -> None:
    conn = _connection()
    _account(conn)
    rec = _record(conn, b"this is not a statement")
    with pytest.raises(NormaliseError, match=str(rec.id)):
        _run()


def test_rejected_file_rows_mark_the_connection(monkeypatch: pytest.MonkeyPatch) -> None:
    conn = _connection()
    acc = _account(conn)
    _record(conn)
    row = StatementRow(
        booked_on=date(2026, 10, 5),
        value_on=None,
        amount=-500,
        currency="CHF",
        description="SYNTH FEE",
        merchant_raw="",
        external_id=None,
    )
    statement = Statement(
        format="mt940",
        accounts=[
            StatementAccount(
                external_id=ACCOUNT_ID,
                name="Account …2957",
                currency="CHF",
                type="current",
                since=date(2026, 10, 5),
                until=date(2026, 10, 5),
                rows=[row],
                rejected=[Rejected(1, "bad_row")],
                closing=StatementBalance(date(2026, 10, 5), 1000, "CHF"),
                skipped={},
            )
        ],
    )

    class _Importer:
        format = "mt940"

        def detect(self, filename: str, head: bytes) -> bool:
            return True

        def parse(self, data: bytes) -> Statement:
            return statement

    monkeypatch.setattr(normalise_module, "importer_named", lambda name: _Importer())
    calls: list[tuple[int, str]] = []
    real: Callable[..., Any] = failures.record_connection_failure

    def spy(connection_id: int, reason: str, *, today: date) -> None:
        calls.append((connection_id, reason))
        real(connection_id, reason, today=today)

    monkeypatch.setattr(normalise_module, "record_connection_failure", spy)

    result = normalise(StageContext(), today=TODAY)

    assert not result.ok
    assert result.counts["rejected_bad_row"] == 1
    assert calls == [(conn.id, "normalise:bad_row")]
    assert Transaction.objects.filter(account=acc).count() == 1


def test_transactions_dispatch_by_connector_type() -> None:
    conn = _connection("file")
    rec = RawRecord.objects.create(
        connection=conn,
        kind=RawRecord.Kind.TRANSACTIONS,
        payload={"account_id": "acc_1", "from": "2026-11-01", "to": "2026-11-14", "pages": []},
        fetched_at=NOW,
        account_external_id="acc_1",
        content_hash="c",
        hash=hashlib.sha256(b"window").hexdigest(),
    )
    with pytest.raises(NormaliseError, match=str(rec.id)):
        _run()


def test_record_locked_once(monkeypatch: pytest.MonkeyPatch) -> None:
    # An inline import normalised the record between listing and locking it.
    conn = _connection()
    acc = _account(conn)
    rec = _record(conn)
    RawRecord.objects.filter(id=rec.id).update(normalised_at=NOW)
    monkeypatch.setattr(normalise_module, "_record_ids", lambda ctx: [rec.id])

    counts = _run()

    assert counts["records"] == 0
    assert Transaction.objects.filter(account=acc).count() == 0
    assert BalanceSnapshot.objects.count() == 0


def _stub_statement(
    monkeypatch: pytest.MonkeyPatch, original_amount: int | None, original_currency: str
) -> None:
    row = StatementRow(
        booked_on=date(2026, 10, 5),
        value_on=None,
        amount=-500,
        currency="CHF",
        description="SYNTH SHOP",
        merchant_raw="SYNTH SHOP",
        external_id="CARD1",
        original_amount=original_amount,
        original_currency=original_currency,
    )
    statement = Statement(
        format="mt940",
        accounts=[
            StatementAccount(
                external_id=ACCOUNT_ID,
                name="Account …2957",
                currency="CHF",
                type="card",
                since=date(2026, 10, 5),
                until=date(2026, 10, 5),
                rows=[row],
                rejected=[],
                closing=None,
                skipped={},
            )
        ],
    )

    class _Importer:
        format = "mt940"

        def detect(self, filename: str, head: bytes) -> bool:
            return True

        def parse(self, data: bytes) -> Statement:
            return statement

    monkeypatch.setattr(normalise_module, "importer_named", lambda name: _Importer())


def test_statement_row_original_lands_on_the_transaction(monkeypatch: pytest.MonkeyPatch) -> None:
    conn = _connection()
    acc = _account(conn, type_="card")
    _record(conn)
    _stub_statement(monkeypatch, -540, "EUR")

    _run()

    txn = Transaction.objects.get(account=acc)
    assert (txn.amount, txn.currency) == (-500, "CHF")
    assert (txn.original_amount, txn.original_currency) == (-540, "EUR")


def test_changed_original_amount_clears_the_conversion(monkeypatch: pytest.MonkeyPatch) -> None:
    conn = _connection()
    acc = _account(conn, type_="card")
    _record(conn)
    _stub_statement(monkeypatch, -540, "EUR")
    _run()
    Transaction.objects.filter(account=acc).update(
        amount_reporting=-480, reporting_currency="GBP", fx_rate=Decimal("0.96"), fx_source="ecb"
    )

    _stub_statement(monkeypatch, -560, "EUR")  # same row, the card reported another original
    counts = _run(since=date(2026, 10, 1))

    txn = Transaction.objects.get(account=acc)
    assert counts["changed"] == 1
    assert (txn.original_amount, txn.original_currency) == (-560, "EUR")
    assert (txn.amount_reporting, txn.reporting_currency, txn.fx_rate, txn.fx_source) == (
        None,
        "",
        None,
        "",
    )
