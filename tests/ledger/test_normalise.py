import contextlib
import logging
import re
from dataclasses import replace
from datetime import UTC, date, datetime
from decimal import Decimal
from itertools import count
from typing import Any

import pytest
from django.db import connection, transaction
from django.test.utils import CaptureQueriesContext

from connections.domain.banksync import NormalisedTransaction
from connections.models import Account, Connection, RawRecord
from ledger.domain.dedupe import dedupe_hash
from ledger.models import FlowKind, Transaction, TransferPair
from ledger.pipeline import NormaliseError, StageContext
from ledger.services import failures
from ledger.services import normalise as normalise_module
from ledger.services.normalise import _transaction, normalise
from ledger.stages import NormaliseStage
from notify.models import Notification
from ops import stages
from tests.factories import (
    AccountFactory,
    CategoryFactory,
    ConnectionFactory,
    RawRecordFactory,
    TransactionFactory,
    TransferPairFactory,
    TripFactory,
)
from tests.rowlocks import DEBITS_FIRST_LOCK, after_row_lock, row_locks, rows_locked_by

pytestmark = pytest.mark.django_db

TODAY = date(2026, 11, 28)
SINCE, UNTIL = "2026-11-01", "2026-11-14"
_seq = count()


def _connection(country: str = "GB") -> Connection:
    return ConnectionFactory.create(
        institution__country=country, institution__connector_type="banksync"
    )


def _account(connection: Connection, ext: str = "acc_1", currency: str = "GBP") -> Account:
    return AccountFactory.create(connection=connection, external_id=ext, currency=currency)


def _row(
    ext: str,
    amount: str = "-12.34",
    *,
    day: str = "2026-11-05",
    currency: str = "GBP",
    pending: bool = False,
    pending_of: str | None = None,
    description: str = "SYNTH SHOP",
    merchant: str | None = None,
    **extra: Any,
) -> dict[str, Any]:
    magnitude = amount.lstrip("-")
    out = amount.startswith("-")
    row: dict[str, Any] = {
        "id": ext,
        "date": day,
        "description": description,
        "amount": amount,
        "debitAmount": magnitude if out else "0",
        "creditAmount": "0" if out else magnitude,
        "currency": currency,
        "pending": pending,
    }
    if pending_of is not None:
        row["pendingTransactionId"] = pending_of
    if merchant is not None:
        row["merchantName"] = merchant
    row.update(extra)
    return row


def _record(
    connection: Connection,
    *pages: list[Any],
    account_ext: str = "acc_1",
    since: str = SINCE,
    until: str = UNTIL,
    fetched_at: datetime | None = None,
) -> RawRecord:
    n = next(_seq)
    payload = {
        "source": "banksync",
        "bank_id": "bank_1",
        "account_id": account_ext,
        "from": since,
        "to": until,
        "content_hash": f"c{n}",
        "pages": [list(p) for p in pages],
        "cache": [],
        "age": [],
    }
    return RawRecordFactory.create(
        connection=connection,
        kind=RawRecord.Kind.TRANSACTIONS,
        payload=payload,
        fetched_at=fetched_at or datetime(2026, 11, 20, 8, n % 60, tzinfo=UTC),
        account_external_id=account_ext,
        content_hash=f"c{n}",
    )


def _run(**ctx: Any) -> dict[str, int]:
    result = normalise(StageContext(**ctx), today=TODAY)
    return dict(result.counts)


def _txn(account: Account, ext: str) -> Transaction:
    return Transaction.objects.get(account=account, external_id=ext)


def _state(account: Account) -> list[tuple[str | None, int, str, str]]:
    rows = Transaction.objects.filter(account=account).order_by("external_id")
    return [(t.external_id, t.amount, t.currency, t.status) for t in rows]


def test_upsert_is_idempotent() -> None:
    conn = _connection()
    acc = _account(conn)
    rec = _record(conn, [_row("t1", "-12.34"), _row("t2", "50.00")], [_row("p1", pending=True)])

    first = _run()
    rec.refresh_from_db()
    assert rec.normalised_at is not None
    before = {t.external_id: (t.id, t.dedupe_hash) for t in Transaction.objects.all()}
    state = _state(acc)

    assert _run() == {**first, "records": 0, "upserted": 0}  # nothing new to do
    RawRecord.objects.filter(id=rec.id).update(normalised_at=None)
    second = _run()

    after = {t.external_id: (t.id, t.dedupe_hash) for t in Transaction.objects.all()}
    assert after == before
    assert (
        _state(acc)
        == state
        == [
            ("p1", -1234, "GBP", "pending"),
            ("t1", -1234, "GBP", "booked"),
            ("t2", 5000, "GBP", "booked"),
        ]
    )
    assert before["t1"][1] == dedupe_hash(
        external_id="t1", booked_on=date(2000, 1, 1), amount=0, currency="GBP", description=""
    )
    assert first["upserted"] == second["upserted"] == 3
    assert first["changed"] == second["changed"] == 0
    assert second["pending_swept"] == second["pending_replaced"] == 0


def test_new_rows_are_left_unconverted_even_in_the_reporting_currency() -> None:
    conn = _connection()
    acc = _account(conn)
    _record(conn, [_row("t1", "-12.34")])
    _run()
    txn = _txn(acc, "t1")
    assert (txn.amount_reporting, txn.reporting_currency) == (None, "")
    assert (txn.fx_rate, txn.fx_source) == (None, "")
    assert (txn.value_on, txn.mcc) == (None, "")


def test_changed_amount_clears_the_conversion_and_auto_pair() -> None:
    conn = _connection()
    acc = _account(conn)
    other = _account(conn, "acc_2")
    _record(
        conn,
        [
            _row("gbp", "-10.00"),
            _row("eur", "-20.00", currency="EUR"),
            _row("same", "-5.00"),
        ],
    )
    _run()
    gbp, eur, same = _txn(acc, "gbp"), _txn(acc, "eur"), _txn(acc, "same")
    Transaction.objects.filter(id=gbp.id).update(
        amount_reporting=-1000, reporting_currency="GBP", fx_source="none"
    )
    Transaction.objects.filter(id=eur.id).update(
        amount_reporting=-1700,
        reporting_currency="GBP",
        fx_rate=Decimal("0.85"),
        fx_source="ecb",
        flow_kind_locked=True,
    )
    Transaction.objects.filter(id=same.id).update(
        amount_reporting=-500, reporting_currency="GBP", fx_source="none"
    )
    gbp_in = TransactionFactory.create(
        account=other, booked_on=date(2026, 11, 5), amount=1000, currency="GBP"
    )
    eur_in = TransactionFactory.create(
        account=other, booked_on=date(2026, 11, 5), amount=2000, currency="EUR"
    )
    same_in = TransactionFactory.create(
        account=other, booked_on=date(2026, 11, 5), amount=500, currency="GBP"
    )
    auto = TransferPairFactory.create(
        out_txn=gbp, in_txn=gbp_in, confidence=Decimal("0.9"), method="auto"
    )
    manual = TransferPairFactory.create(
        out_txn=eur, in_txn=eur_in, confidence=Decimal("1"), method="manual"
    )
    untouched = TransferPairFactory.create(
        out_txn=same, in_txn=same_in, confidence=Decimal("0.9"), method="auto"
    )

    # The amount changes on the GBP row, the date on the EUR row; "same" doesn't change.
    _record(
        conn,
        [
            _row("gbp", "-12.00"),
            _row("eur", "-20.00", currency="EUR", day="2026-11-06"),
            _row("same", "-5.00", description="SYNTH SHOP RENAMED"),
        ],
    )
    counts = _run()

    assert counts["changed"] == 2
    gbp.refresh_from_db()
    eur.refresh_from_db()
    same.refresh_from_db()
    assert (gbp.amount, gbp.amount_reporting, gbp.fx_rate, gbp.fx_source) == (-1200, None, None, "")
    assert gbp.reporting_currency == eur.reporting_currency == ""
    assert (eur.booked_on, eur.amount_reporting, eur.fx_rate, eur.fx_source) == (
        date(2026, 11, 6),
        None,
        None,
        "",
    )
    assert eur.flow_kind_locked is True
    assert (same.amount_reporting, same.reporting_currency, same.fx_source, same.description) == (
        -500,
        "GBP",
        "none",
        "SYNTH SHOP RENAMED",
    )
    assert not TransferPair.objects.filter(id=auto.id).exists()
    assert TransferPair.objects.filter(id=manual.id).exists()
    assert TransferPair.objects.filter(id=untouched.id).exists()
    assert Transaction.objects.filter(id=gbp_in.id).exists()  # only the pair goes


def test_changed_in_leg_clears_its_auto_pair() -> None:
    conn = _connection()
    acc = _account(conn)
    other = _account(conn, "acc_2")
    _record(conn, [_row("in", "10.00")])
    _run()
    in_leg = _txn(acc, "in")
    out_leg = TransactionFactory.create(
        account=other, booked_on=date(2026, 11, 5), amount=-1000, currency="GBP"
    )
    auto = TransferPairFactory.create(
        out_txn=out_leg, in_txn=in_leg, confidence=Decimal("0.9"), method="auto"
    )

    _record(conn, [_row("in", "11.00")])
    assert _run()["changed"] == 1

    assert not TransferPair.objects.filter(id=auto.id).exists()
    assert Transaction.objects.filter(id=out_leg.id).exists()
    assert _txn(acc, "in").amount == 1100


def test_changed_currency_on_a_converted_row_is_cleared() -> None:
    conn = _connection()
    acc = _account(conn)
    _record(conn, [_row("t1", "-10.00")])
    _run()
    Transaction.objects.filter(external_id="t1").update(
        amount_reporting=-1000, reporting_currency="GBP", fx_source="none"
    )
    _record(conn, [_row("t1", "-10.00", currency="EUR")])
    assert _run()["changed"] == 1
    txn = _txn(acc, "t1")
    assert (txn.currency, txn.amount_reporting, txn.reporting_currency) == ("EUR", None, "")
    assert txn.fx_source == ""


def test_pending_replaced_by_posted_link() -> None:
    conn = _connection()
    acc = _account(conn)
    elsewhere = _account(conn, "acc_2")
    # The pending rows sit outside the second window, so only the link can remove them.
    old_since, old_until = "2026-10-20", "2026-10-31"
    _record(
        conn,
        [
            _row("p1", pending=True, day="2026-10-30"),
            _row("p2", pending=True, day="2026-10-30"),
            _row("b_old", day="2026-10-30"),
        ],
        since=old_since,
        until=old_until,
    )
    other_p1 = _row("p1", pending=True, day="2026-10-30")
    _record(conn, [other_p1], account_ext="acc_2", since=old_since, until=old_until)
    _run()

    _record(
        conn,
        [
            _row("t1", pending_of="p1"),
            _row("t2", pending_of="b_old"),  # points at a booked row: not a pending
            _row("t3", pending_of="nowhere"),
            _row("p3", pending=True, pending_of="p2"),  # only a booked row replaces
        ],
    )
    counts = _run()

    assert counts["pending_replaced"] == 1
    assert counts["pending_swept"] == 0
    assert [e for e, *_ in _state(acc)] == ["b_old", "p2", "p3", "t1", "t2", "t3"]
    assert [e for e, *_ in _state(elsewhere)] == ["p1"]  # another account's pending stays


def test_pending_twin_in_the_same_record_is_never_created() -> None:
    conn = _connection()
    acc = _account(conn)
    # The pending twin sits on another page, after the booked row, so order can't save it.
    rec = _record(
        conn,
        [_row("t1", pending_of="p1"), _row("p_other", pending=True)],
        [_row("p1", pending=True)],
    )
    counts = _run()

    assert counts["pending_replaced"] == 1
    assert counts["pending_swept"] == 0
    assert counts["upserted"] == 2
    assert [(e, s) for e, _, _, s in _state(acc)] == [("p_other", "pending"), ("t1", "booked")]
    before = {t.external_id: t.id for t in Transaction.objects.filter(account=acc)}

    RawRecord.objects.filter(id=rec.id).update(normalised_at=None)
    again = _run()

    assert {t.external_id: t.id for t in Transaction.objects.filter(account=acc)} == before
    assert again["pending_replaced"] == 1
    assert again["pending_swept"] == 0


def test_pending_twin_in_the_same_record_also_removes_the_stored_one() -> None:
    conn = _connection()
    acc = _account(conn)
    _record(conn, [_row("p1", pending=True)], since="2026-10-20", until="2026-10-31")
    _run()
    # The new read lists both the pending p1 and its posted row; the stored p1 still goes.
    _record(conn, [_row("p1", pending=True), _row("t1", pending_of="p1")])
    counts = _run()
    assert counts["pending_replaced"] == 1  # one replacement, not two
    assert [(e, s) for e, _, _, s in _state(acc)] == [("t1", "booked")]


def test_booked_twin_with_the_linked_id_is_kept_as_a_status_flip() -> None:
    conn = _connection()
    acc = _account(conn)
    _record(conn, [_row("p1", pending=True)])
    _run()
    pending_id = _txn(acc, "p1").id
    # p1 arrives booked in the same read as another booked row that points at it.
    _record(conn, [_row("p1"), _row("t1", pending_of="p1")])
    counts = _run()
    assert counts["pending_replaced"] == 0
    assert _txn(acc, "p1").id == pending_id
    assert [(e, s) for e, _, _, s in _state(acc)] == [("p1", "booked"), ("t1", "booked")]


def test_booked_row_with_the_pending_id_updates_its_status() -> None:
    conn = _connection()
    acc = _account(conn)
    _record(conn, [_row("t1", "-9.99", pending=True)])
    _run()
    pending_id = _txn(acc, "t1").id

    _record(conn, [_row("t1", "-9.99", pending_of="t1")])
    counts = _run()

    txn = _txn(acc, "t1")
    assert (txn.id, txn.status) == (pending_id, "booked")
    assert counts["pending_replaced"] == counts["pending_swept"] == 0
    assert Transaction.objects.count() == 1


def test_pending_without_link_is_swept() -> None:
    conn = _connection()
    acc = _account(conn)
    elsewhere = _account(conn, "acc_2")
    _record(
        conn,
        [
            _row("p1", pending=True, day="2026-11-01"),  # on the window's first day
            _row("p2", pending=True, day="2026-11-14"),  # on its last day
            _row("p_keep", pending=True, day="2026-11-10"),
        ],
    )
    before = _row("p_before", pending=True, day="2026-10-31")
    after = _row("p_after", pending=True, day="2026-11-15")
    _record(conn, [before], since="2026-10-25", until="2026-10-31")
    _record(conn, [after], since="2026-11-15", until="2026-11-20")
    _record(conn, [_row("p1", pending=True, day="2026-11-01")], account_ext="acc_2")
    _run()

    # p1 posted as t1 without a link; p2 vanished; p_keep is still pending.
    _record(conn, [_row("t1", day="2026-11-02"), _row("p_keep", pending=True, day="2026-11-10")])
    counts = _run()

    assert counts["pending_swept"] == 2
    assert counts["pending_replaced"] == 0
    assert [e for e, *_ in _state(acc)] == ["p_after", "p_before", "p_keep", "t1"]
    assert [e for e, *_ in _state(elsewhere)] == ["p1"]


def test_booked_rows_are_never_swept() -> None:
    conn = _connection()
    acc = _account(conn)
    _record(conn, [_row("t1"), _row("t2", day="2026-11-14")])
    _run()
    _record(conn, [])  # same window, now empty
    counts = _run()
    assert counts["pending_swept"] == 0
    assert [e for e, *_ in _state(acc)] == ["t1", "t2"]


def test_rerun_with_since_in_fetch_order_ends_in_latest_state() -> None:
    conn = _connection()
    acc = _account(conn)
    # B is created first (lower id) but fetched later: fetch order must win, not id order.
    rec_b = _record(
        conn,
        [_row("t1", "-7.50", pending_of="p1", day="2026-11-06")],
        fetched_at=datetime(2026, 11, 21, 8, tzinfo=UTC),
    )
    rec_a = _record(
        conn,
        [_row("p1", "-7.50", pending=True)],
        fetched_at=datetime(2026, 11, 20, 8, tzinfo=UTC),
    )
    old = _record(
        conn,
        [_row("ancient", day="2026-09-05")],
        since="2026-09-01",
        until="2026-09-14",
        fetched_at=datetime(2026, 9, 15, 8, tzinfo=UTC),
    )
    _run()
    assert _state(acc) == [("ancient", -1234, "GBP", "booked"), ("t1", -750, "GBP", "booked")]
    old.refresh_from_db()
    old_marked = old.normalised_at

    counts = _run(since=date(2026, 11, 5))

    assert counts["records"] == 2  # A and B; the September window ends before `since`
    assert _state(acc) == [("ancient", -1234, "GBP", "booked"), ("t1", -750, "GBP", "booked")]
    old.refresh_from_db()
    assert old.normalised_at == old_marked
    for rec in (rec_a, rec_b):
        rec.refresh_from_db()
        assert rec.normalised_at is not None


def test_since_includes_a_window_ending_on_that_day() -> None:
    conn = _connection()
    _account(conn)
    _record(conn, [_row("t1")])
    _run()
    assert _run(since=date(2026, 11, 14))["records"] == 1
    assert _run(since=date(2026, 11, 15))["records"] == 0


def test_connection_ids_limit_which_records_are_touched() -> None:
    mine, theirs = _connection(), _connection()
    mine_acc, theirs_acc = _account(mine), _account(theirs)
    _record(mine, [_row("t1")])
    other = _record(theirs, [_row("t1")])

    counts = _run(connection_ids=(mine.id,))

    assert counts["records"] == 1
    assert [e for e, *_ in _state(mine_acc)] == ["t1"]
    assert _state(theirs_acc) == []
    other.refresh_from_db()
    assert other.normalised_at is None


def test_rejected_row_marks_connection_but_keeps_others(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn = _connection()
    acc = _account(conn)
    fine = _connection()
    _account(fine)
    _record(conn, [_row("p_old", pending=True)])
    _record(fine, [_row("t9")])
    _run()

    calls: list[tuple[int, str]] = []
    real = failures.record_connection_failure

    def spy(connection_id: int, code: str, *, today: date) -> None:
        calls.append((connection_id, code))
        real(connection_id, code, today=today)

    monkeypatch.setattr(normalise_module, "record_connection_failure", spy)
    private = "PRIVATE MERCHANT 42"
    rec = _record(
        conn,
        [
            _row("t1", description=private),
            _row("t2", "-1.00", description=private, debitAmount="1.00", creditAmount="1.00"),
        ],
        [{"id": "t3", "description": private}, _row("t4", "-1.001")],
    )
    rec2 = _record(conn, [{"id": "t5"}], since="2026-10-01", until="2026-10-14")

    with caplog.at_level(logging.DEBUG, logger="ledger.services.normalise"):
        result = normalise(StageContext(), today=TODAY)

    assert result.name == "normalise"
    assert result.ok is False
    assert result.counts["rejected_ambiguous_direction"] == 1
    assert result.counts["rejected_bad_row"] == 2
    assert result.counts["rejected_bad_precision"] == 1
    assert result.counts["sweep_skipped"] == 2
    assert result.counts["pending_swept"] == 0
    assert [e for e, *_ in _state(acc)] == ["p_old", "t1"]  # good rows kept, no sweep
    for r in (rec, rec2):
        r.refresh_from_db()
        assert r.normalised_at is not None

    conn.refresh_from_db()
    fine.refresh_from_db()
    assert conn.status == "error"
    assert conn.last_error.startswith("normalise:")
    assert fine.status == "active"
    assert sorted(calls) == [
        (conn.id, "normalise:ambiguous_direction"),
        (conn.id, "normalise:bad_precision"),
        (conn.id, "normalise:bad_row"),
    ]
    assert Notification.objects.filter(dedupe_key__startswith=f"sync_issue:{conn.id}:").count() == 3

    messages = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
    assert messages == [
        f"raw record {rec.id} row 1 rejected: ambiguous_direction",
        f"raw record {rec.id} row 2 rejected: bad_row",
        f"raw record {rec.id} row 3 rejected: bad_precision",
        f"raw record {rec2.id} row 0 rejected: bad_row",
    ]
    assert all(private not in r.getMessage() for r in caplog.records)


def test_merchant_and_country_from_provider_fields() -> None:
    # The institution is in GB and the descriptors end in place names, but BankSync
    # sends no location field, so every country is blank: nothing is guessed (#101).
    conn = _connection(country="GB")
    acc = _account(conn)
    long_raw = "SYNTH " + "X" * 300
    _record(
        conn,
        [
            _row(
                "named",
                description="CARD PAYMENT TO SQ *SYNTH CAFE PARIS FR",
                merchant="Synth  Cafe",
            ),
            _row("desc", description="  SYNTH\tSHOP   MADRID ESP "),
            _row("long", description=long_raw),
        ],
    )
    _run()

    assert [t.country for t in Transaction.objects.filter(account=acc)] == ["", "", ""]
    assert _txn(acc, "named").merchant == "Synth Cafe"
    assert _txn(acc, "desc").merchant == "SYNTH SHOP MADRID ESP"
    long = _txn(acc, "long")
    assert long.merchant == long_raw[:255]
    assert long.description == long_raw  # the descriptor is kept whole


def test_a_provider_location_becomes_the_country() -> None:
    # The stage itself is connector-neutral: a parser that sends a location gets a country.
    acc = _account(_connection())
    row = NormalisedTransaction(
        external_id="t1",
        booked_on=date(2026, 11, 5),
        amount=-100,
        currency="EUR",
        description="SYNTH",
        merchant_raw="SYNTH",
        pending=False,
        pending_of=None,
    )
    assert _transaction(acc, row).country == ""
    assert _transaction(acc, replace(row, location="FRA")).country == "FR"
    assert _transaction(acc, replace(row, location="Atlantis")).country == ""


def test_flow_kind_and_review_fields_untouched() -> None:
    conn = _connection()
    acc = _account(conn)
    _record(conn, [_row("t1", "-10.00")])
    _run()
    category = CategoryFactory.create(name="Synthetic groceries")
    trip = TripFactory.create(name="Synthetic trip", start=date(2026, 11, 1))
    Transaction.objects.filter(external_id="t1").update(
        flow_kind=FlowKind.TRANSFER,
        category=category,
        trip=trip,
        needs_review=True,
        review_reason="transfer_unmatched",
        flow_kind_locked=True,
        merchant="Admin edit",
    )

    _record(conn, [_row("t1", "-11.00", description="SYNTH SHOP NEW", day="2026-11-07")])
    _run()

    txn = _txn(acc, "t1")
    assert (txn.flow_kind, txn.category_id, txn.trip_id) == ("transfer", category.id, trip.id)
    assert (txn.needs_review, txn.review_reason, txn.flow_kind_locked) == (
        True,
        "transfer_unmatched",
        True,
    )
    assert (txn.amount, txn.booked_on, txn.description) == (
        -1100,
        date(2026, 11, 7),
        "SYNTH SHOP NEW",
    )
    assert txn.merchant == "SYNTH SHOP NEW"  # the stage owns merchant


def test_duplicate_id_in_one_record_keeps_the_last() -> None:
    conn = _connection()
    acc = _account(conn)
    _record(conn, [_row("t1", "-1.00", pending=True)], [_row("t1", "-2.00")])
    counts = _run()
    assert _state(acc) == [("t1", -200, "GBP", "booked")]
    assert counts["upserted"] == 1
    assert counts["duplicate_ids"] == 1


def test_record_without_account_is_counted_and_marked(caplog: pytest.LogCaptureFixture) -> None:
    conn = _connection()
    _account(conn, "acc_other")
    rec = _record(conn, [_row("t1", description="SECRET SHOP")])
    with caplog.at_level(logging.WARNING, logger="ledger.services.normalise"):
        counts = _run()
    assert counts["no_account"] == 1
    assert Transaction.objects.count() == 0
    rec.refresh_from_db()
    assert rec.normalised_at is not None
    assert [r.getMessage() for r in caplog.records] == [
        f"raw record {rec.id} has no account on connection {conn.id}"
    ]


def test_account_on_another_connection_is_not_used() -> None:
    conn, other = _connection(), _connection()
    _account(other)  # same external id, wrong connection
    _record(conn, [_row("t1")])
    assert _run()["no_account"] == 1
    assert Transaction.objects.count() == 0


def test_malformed_envelope_stops_the_run_with_only_the_id() -> None:
    conn = _connection()
    acc = _account(conn)
    good = _record(conn, [_row("t1")], fetched_at=datetime(2026, 11, 20, 7, tzinfo=UTC))
    bad = _record(conn, [_row("t2")], fetched_at=datetime(2026, 11, 20, 9, tzinfo=UTC))
    payload = dict(bad.payload)
    payload["pages"] = {"not": "a list", "merchant": "SECRET"}
    RawRecord.objects.filter(id=bad.id).update(payload=payload)

    with pytest.raises(NormaliseError) as err:
        _run()

    assert str(err.value) == f"raw record {bad.id} has a malformed envelope"
    good.refresh_from_db()
    bad.refresh_from_db()
    assert good.normalised_at is not None  # committed before the bad record
    assert bad.normalised_at is None
    assert [e for e, *_ in _state(acc)] == ["t1"]


def test_other_raw_kinds_are_ignored() -> None:
    conn = _connection()
    _account(conn)
    rec = _record(conn, [_row("t1")])
    RawRecord.objects.filter(id=rec.id).update(kind=RawRecord.Kind.BALANCES)
    assert _run()["records"] == 0


def test_stage_wraps_normalise() -> None:
    conn = _connection()
    acc = _account(conn)
    _record(conn, [_row("t1")])
    result = NormaliseStage().run(StageContext())
    assert (result.name, result.ok, result.counts["upserted"]) == ("normalise", True, 1)
    assert [e for e, *_ in _state(acc)] == ["t1"]
    assert isinstance(stages.SYNC_STAGES[1], NormaliseStage)


def test_flow_hint_is_stored_and_follows_the_provider() -> None:
    conn = _connection()
    acc = _account(conn)
    _record(conn, [_row("t1", "-10.00", type="transfer"), _row("t2", "-5.00", type="debit")])
    _run()
    assert _txn(acc, "t1").flow_hint == "transfer"
    assert _txn(acc, "t2").flow_hint == ""

    _record(conn, [_row("t1", "-10.00", type="debit"), _row("t2", "-5.00", type="fee")])
    _run()
    assert _txn(acc, "t1").flow_hint == ""
    assert _txn(acc, "t2").flow_hint == "fee"


# --- lock order (#348) ----------------------------------------------------------------------


class _Undo(Exception):
    pass


def test_a_record_locks_every_stored_row_it_writes_in_one_statement_debits_first() -> None:
    """Updates and deletes lock rows in whatever order they reach them, and can deadlock
    against an edit locking the same rows debits first (`ledger.locking`). So the rows a
    record changes, and the pending rows it may replace or sweep, are locked together first.
    A credit has the lowest id here."""
    conn = _connection()
    acc = _account(conn)
    _record(
        conn,
        [
            _row("t0", "50.00"),
            _row("t1", "-12.34"),
            _row("old", "-1.00", day="2026-10-01"),
            _row("p1", pending=True),
            _row("p2", pending=True),
        ],
    )
    _run()
    ids = {t.external_id: t.id for t in Transaction.objects.filter(account=acc)}
    assert ids["t0"] < ids["t1"]
    _record(
        conn,
        [_row("t0", "55.00"), _row("t1", "-13.00"), _row("t3", pending_of="p2")],
    )

    counts: dict[str, int] = {}
    # Rolled back, so the lock query can be run again on the rows it saw.
    with (
        CaptureQueriesContext(connection) as ctx,
        contextlib.suppress(_Undo),
        transaction.atomic(),
    ):
        counts = _run()
        raise _Undo
    assert (counts["changed"], counts["pending_replaced"], counts["pending_swept"]) == (2, 1, 1)

    rows = row_locks(ctx.captured_queries)
    assert len(rows) == 1, rows
    assert re.search(DEBITS_FIRST_LOCK, rows[0]), rows[0]
    assert rows_locked_by(rows[0]) == {ids["t0"], ids["t1"], ids["p1"], ids["p2"]}


def test_a_pending_row_stored_after_the_lock_waits_for_the_next_read() -> None:
    """Sweeping it would lock it late, after rows locked in order, so it stays for now."""
    conn = _connection()
    acc = _account(conn)
    _record(conn, [_row("t1", "-12.34")])
    _run()
    _record(conn, [_row("t1", "-13.00")])

    def store_pending() -> None:
        TransactionFactory.create(
            account=acc,
            external_id="late",
            booked_on=date(2026, 11, 5),
            status=Transaction.Status.PENDING,
        )

    with after_row_lock(store_pending):
        counts = _run()
    assert counts["pending_swept"] == 0
    assert Transaction.objects.filter(account=acc, external_id="late").exists()

    _record(conn, [_row("t1", "-13.00")])
    assert _run()["pending_swept"] == 1
    assert not Transaction.objects.filter(account=acc, external_id="late").exists()
