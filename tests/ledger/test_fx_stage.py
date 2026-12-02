"""The FX stage and the daily rates task (spec S4.5). Every rate and amount is hand-computed."""

import ast
import contextlib
import json
import logging
import re
from collections.abc import Iterable
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest
from django.db import connection, transaction
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from iso4217 import Currency

from connections.connectors.frankfurter import BASE_URL
from connections.models import Account, BalanceSnapshot
from ledger.models import FxRate, Transaction
from ledger.pipeline import StageContext
from ledger.services.fx import convert_to_reporting, ensure_rates
from ledger.stages import FxRatesTask, FxStage
from ops import stages
from tests.factories import (
    AccountFactory,
    BalanceSnapshotFactory,
    FxRateFactory,
    TransactionFactory,
)
from tests.rowlocks import DEBITS_FIRST_LOCK, after_row_lock, row_locks, rows_locked_by

pytestmark = pytest.mark.django_db

ROOT = Path(__file__).resolve().parents[2]
FRI = date(2026, 11, 20)
SAT = date(2026, 11, 21)
MON = date(2026, 11, 23)


# --- fixtures ---------------------------------------------------------------------------


def _account(currency: str = "GBP") -> Account:
    return AccountFactory.create(currency=currency)


def _txn(account: Account, amount: int, currency: str, booked_on: date, **kw: Any) -> Transaction:
    return TransactionFactory.create(
        account=account,
        booked_on=booked_on,
        amount=amount,
        currency=currency,
        **kw,
    )


def _weekdays(start: date, end: date) -> Iterable[date]:
    day = start
    while day <= end:
        if day.weekday() < 5:
            yield day
        day += timedelta(days=1)


def _seed(currency: str, quote: str, rate: str, start: date, end: date) -> None:
    FxRate.objects.bulk_create(
        FxRate(date=d, currency=currency, quote_currency=quote, rate=Decimal(rate))
        for d in _weekdays(start, end)
    )


class Frankfurter:
    """A mock Frankfurter that serves `quotes` inside the requested range and records requests."""

    def __init__(self, quotes: list[dict[str, Any]] | None = None, status: int = 200) -> None:
        self.quotes = quotes or []
        self.status = status
        self.requests: list[httpx.Request] = []

    def _handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.status != 200:
            return httpx.Response(self.status, text="synthetic outage")
        start = request.url.params["from"]
        end = request.url.params["to"]
        body = [q for q in self.quotes if start <= q["date"] <= end]
        # Rates go out as JSON numbers, exactly as written, like Frankfurter's.
        items = (
            f'{{"date": {json.dumps(q["date"])}, "base": "EUR", '
            f'"quote": {json.dumps(q["quote"])}, "rate": {q["rate"]}}}'
            for q in body
        )
        return httpx.Response(200, text=f"[{', '.join(items)}]")

    def client(self) -> httpx.Client:
        return httpx.Client(base_url=BASE_URL, transport=httpx.MockTransport(self._handle))


def _no_fetch() -> httpx.Client:
    def fail(request: httpx.Request) -> httpx.Response:
        pytest.fail(f"no rate fetch should happen here: {request.url}")

    return httpx.Client(base_url=BASE_URL, transport=httpx.MockTransport(fail))


def _quote(day: date, quote: str, rate: str) -> dict[str, Any]:
    return {"date": day.isoformat(), "base": "EUR", "quote": quote, "rate": rate}


def _run(http: httpx.Client, today: date, **ctx: Any) -> tuple[bool, dict[str, int]]:
    result = convert_to_reporting(StageContext(**ctx), http=http, today=today)
    assert result.name == "fx"
    return result.ok, dict(result.counts)


def _counts(**nonzero: int) -> dict[str, int]:
    base = dict.fromkeys(
        [
            "converted_same",
            "converted_card",
            "converted_ecb",
            "no_rate",
            "waiting",
            "kept",
            "rates_written",
        ],
        0,
    )
    return base | nonzero


def _fx(row: Transaction) -> tuple[int | None, str, Decimal | None, str]:
    row.refresh_from_db()
    return (row.amount_reporting, row.reporting_currency, row.fx_rate, row.fx_source)


# --- the stage ----------------------------------------------------------------------------


def test_reporting_currency_rows_convert_without_rates() -> None:
    acc = _account()
    booked = _txn(acc, -4567, "GBP", FRI)
    pending = _txn(acc, -320, "GBP", MON, status=Transaction.Status.PENDING)
    ok, counts = _run(_no_fetch(), MON)
    assert ok
    assert counts == _counts(converted_same=2)
    assert _fx(booked) == (-4567, "GBP", None, "none")
    assert _fx(pending) == (-320, "GBP", None, "none")


def test_a_failed_write_rolls_back_every_conversion(monkeypatch: pytest.MonkeyPatch) -> None:
    acc = _account()
    same = _txn(acc, -4567, "GBP", FRI)
    foreign = _txn(acc, -1250, "EUR", FRI)
    _seed("EUR", "GBP", "0.8", FRI - timedelta(days=7), MON)

    def boom(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("write failed")

    monkeypatch.setattr("ledger.services.fx._convert_foreign", boom)
    with pytest.raises(RuntimeError):
        _run(_no_fetch(), MON)
    # The same-currency row was updated before the failure, and that update is undone too.
    assert _fx(same) == (None, "", None, "")
    assert _fx(foreign) == (None, "", None, "")


@override_settings(REPORTING_CURRENCY="EUR")
def test_changing_the_reporting_currency_reconverts() -> None:
    acc = _account()
    # Converted while the setting was GBP.
    eur = _txn(
        acc, -1250, "EUR", FRI,
        amount_reporting=-1043, reporting_currency="GBP", fx_rate=Decimal("0.83415"),
        fx_source="ecb",
    )  # fmt: skip
    gbp = _txn(acc, -1001, "GBP", FRI, amount_reporting=-1001, reporting_currency="GBP",
               fx_source="none")  # fmt: skip
    snap = BalanceSnapshotFactory.create(
        account=acc, as_of=FRI, amount=1001, currency="GBP", amount_reporting=1001,
        reporting_currency="GBP",
    )  # fmt: skip
    # GBP -> EUR is 1 / 0.80 = 1.25, cached for every weekday of [FRI - 7, MON].
    _seed("GBP", "EUR", "1.2500000000", FRI - timedelta(days=7), MON)
    ok, counts = _run(_no_fetch(), MON)
    assert ok
    assert counts == _counts(converted_same=1, converted_ecb=2)
    assert _fx(eur) == (-1250, "EUR", None, "none")
    # -1001 pence * 1.25 = -1251.25 euro cents -> -1251
    assert _fx(gbp) == (-1251, "EUR", Decimal("1.2500000000"), "ecb")
    snap.refresh_from_db()
    assert (snap.amount_reporting, snap.reporting_currency) == (1251, "EUR")


def _card_row(acc: Account) -> Transaction:
    return _txn(acc, -2000, "CHF", FRI, original_amount=-1800, original_currency="GBP")


def test_a_card_row_uses_its_own_amount_with_no_rate_fetch() -> None:
    row = _card_row(_account("CHF"))
    ok, counts = _run(_no_fetch(), MON)
    assert ok
    assert counts == _counts(converted_card=1)
    assert _fx(row) == (-1800, "GBP", Decimal("0.9000000000"), "card")
    # A second run changes nothing.
    assert _run(_no_fetch(), MON) == (True, _counts())
    assert _fx(row) == (-1800, "GBP", Decimal("0.9000000000"), "card")


def test_a_windowed_rerun_counts_no_card_row_it_leaves_unchanged() -> None:
    row = _card_row(_account("CHF"))
    window = {"since": FRI - timedelta(days=3), "until": MON}
    assert _run(_no_fetch(), MON, **window) == (True, _counts(converted_card=1))
    # The window puts the converted row back in scope, but there is nothing to change.
    assert _run(_no_fetch(), MON, **window) == (True, _counts())
    assert _fx(row) == (-1800, "GBP", Decimal("0.9000000000"), "card")


def test_a_windowed_rerun_still_rewrites_a_card_row_whose_values_drifted() -> None:
    row = _card_row(_account("CHF"))
    window = {"since": FRI - timedelta(days=3), "until": MON}
    _run(_no_fetch(), MON, **window)
    Transaction.objects.filter(id=row.id).update(fx_rate=Decimal("0.5"))
    assert _run(_no_fetch(), MON, **window) == (True, _counts(converted_card=1))
    assert _fx(row) == (-1800, "GBP", Decimal("0.9000000000"), "card")


@override_settings(REPORTING_CURRENCY="EUR")
def test_a_card_row_converted_for_another_reporting_currency_reconverts_at_ecb() -> None:
    row = _card_row(_account("CHF"))
    row.amount_reporting, row.reporting_currency = -1800, "GBP"
    row.fx_rate, row.fx_source = Decimal("0.9"), "card"
    row.save()
    # CHF -> EUR is 1.05: -2000 centimes * 1.05 = -2100 euro cents.
    _seed("CHF", "EUR", "1.0500000000", FRI - timedelta(days=7), MON)
    ok, counts = _run(_no_fetch(), MON)
    assert ok
    assert counts == _counts(converted_ecb=1)
    assert _fx(row) == (-2100, "EUR", Decimal("1.0500000000"), "ecb")
    assert _run(_no_fetch(), MON) == (True, _counts())


def test_a_zero_row_with_a_zero_original_still_converts_at_ecb() -> None:
    row = _txn(_account("CHF"), 0, "CHF", FRI, original_amount=0, original_currency="GBP")
    # The card pass refuses a zero amount (no implied rate), so the ECB pass must take it.
    _seed("CHF", "GBP", "0.9000000000", FRI - timedelta(days=7), MON)
    ok, counts = _run(_no_fetch(), MON)
    assert ok
    assert counts == _counts(converted_ecb=1)
    assert _fx(row) == (0, "GBP", Decimal("0.9000000000"), "ecb")


def test_a_row_with_a_zero_original_converts_at_ecb() -> None:
    row = _txn(_account("CHF"), -2000, "CHF", FRI, original_amount=0, original_currency="GBP")
    # The card pass refuses a zero original (it would write a rate of zero), so ECB takes it.
    _seed("CHF", "GBP", "0.9000000000", FRI - timedelta(days=7), MON)
    ok, counts = _run(_no_fetch(), MON)
    assert ok
    assert counts == _counts(converted_ecb=1)
    assert _fx(row) == (-1800, "GBP", Decimal("0.9000000000"), "ecb")


def test_an_ecb_row_takes_the_card_amount_when_reporting_becomes_its_original() -> None:
    row = _card_row(_account("CHF"))
    row.amount_reporting, row.reporting_currency = -2100, "EUR"
    row.fx_rate, row.fx_source = Decimal("1.05"), "ecb"
    row.save()
    ok, counts = _run(_no_fetch(), MON)
    assert ok
    assert counts == _counts(converted_card=1)
    assert _fx(row) == (-1800, "GBP", Decimal("0.9000000000"), "card")


def test_saturday_row_waits_then_uses_friday(monkeypatch: pytest.MonkeyPatch) -> None:
    acc = _account()
    row = _txn(acc, -1250, "EUR", SAT)
    week = [_quote(d, "GBP", "0.83415") for d in _weekdays(date(2026, 11, 16), FRI)]
    frankfurter = Frankfurter([*week, _quote(MON, "GBP", "0.83500")])

    ok, counts = _run(frankfurter.client(), SAT + timedelta(days=1))
    assert ok
    assert counts == _counts(waiting=1, rates_written=5)  # EUR->GBP, Mon 16th to Fri 20th
    assert _fx(row) == (None, "", None, "")

    # The daily task fetches Monday's rates; then the row converts at Friday's.
    monkeypatch.setattr(timezone, "localdate", lambda: MON)
    daily = FxRatesTask(http_factory=frankfurter.client).run(StageContext())
    assert daily.name == "fx_rates"
    assert daily.ok
    assert dict(daily.counts) == {"rates_written": 6}
    ok, counts = _run(_no_fetch(), MON)
    assert ok
    assert counts == _counts(converted_ecb=1)
    # -1250 cents * 0.83415 = -1042.6875 pence -> -1043
    assert _fx(row) == (-1043, "GBP", Decimal("0.8341500000"), "ecb")


def test_saturday_row_converts_when_the_stage_fetches_monday() -> None:
    acc = _account()
    row = _txn(acc, -1250, "EUR", SAT)
    _seed("EUR", "GBP", "0.83415", SAT - timedelta(days=7), FRI)
    frankfurter = Frankfurter([_quote(MON, "GBP", "0.83500")])
    ok, counts = _run(frankfurter.client(), MON)
    assert ok
    assert counts == _counts(converted_ecb=1, rates_written=1)
    assert [dict(r.url.params) for r in frankfurter.requests] == [
        {"from": "2026-11-23", "to": "2026-11-23", "base": "EUR", "providers": "ecb"}
    ]
    # Monday's publication releases the row; it still converts at Friday's rate:
    # -1250 cents * 0.83415 = -1042.6875 pence -> -1043
    assert _fx(row) == (-1043, "GBP", Decimal("0.8341500000"), "ecb")


def test_until_bounds_the_fetch() -> None:
    acc = _account()
    wed = date(2026, 11, 18)
    row = _txn(acc, 1000, "EUR", wed)
    frankfurter = Frankfurter([_quote(wed, "GBP", "0.84"), _quote(FRI, "GBP", "0.85")])
    ok, counts = _run(frankfurter.client(), MON, since=date(2026, 11, 16), until=wed)
    assert ok
    # [wed - 7, until]: Friday's quote is outside the window, so it isn't asked for.
    assert [dict(r.url.params) for r in frankfurter.requests] == [
        {"from": "2026-11-11", "to": "2026-11-18", "base": "EUR", "providers": "ecb"}
    ]
    assert counts == _counts(converted_ecb=1, rates_written=1)
    assert _fx(row) == (840, "GBP", Decimal("0.8400000000"), "ecb")  # 1000 * 0.84


def test_unknown_currency_counts_no_rate_and_stays_ok() -> None:
    acc = _account()
    row = _txn(acc, -5000, "AED", FRI)  # synthetic: the ECB doesn't publish AED
    _seed("EUR", "GBP", "0.83415", FRI - timedelta(days=7), MON)
    for _ in range(2):  # counted in every run, never a failure
        ok, counts = _run(_no_fetch(), MON)
        assert ok
        assert counts == _counts(no_rate=1)
        assert _fx(row) == (None, "", None, "")


@override_settings(REPORTING_CURRENCY="AED")
def test_reporting_currency_the_ecb_does_not_publish_counts_no_rate() -> None:
    acc = _account()
    aed = _txn(acc, -700, "AED", FRI)
    eur = _txn(acc, -1250, "EUR", FRI)
    frankfurter = Frankfurter([_quote(FRI, "GBP", "0.83415"), _quote(FRI, "USD", "1.05")])
    ok, counts = _run(frankfurter.client(), MON)
    assert ok
    assert counts == _counts(converted_same=1, no_rate=1)
    assert _fx(aed) == (-700, "AED", None, "none")
    assert _fx(eur) == (None, "", None, "")


def test_converted_row_never_changes_on_rerun() -> None:
    acc = _account()
    row = _txn(acc, -1250, "EUR", FRI)
    same = _txn(acc, -999, "GBP", FRI)
    _seed("EUR", "GBP", "0.8341500000", FRI - timedelta(days=7), MON)
    ok, counts = _run(_no_fetch(), MON)
    assert ok
    assert counts == _counts(converted_same=1, converted_ecb=1)
    converted = (-1043, "GBP", Decimal("0.8341500000"), "ecb")
    assert _fx(row) == converted

    # A later rate (a correction, say) doesn't touch a row that is already converted.
    FxRate.objects.filter(date=FRI, currency="EUR").update(rate=Decimal("0.9"))
    ok, counts = _run(_no_fetch(), MON)
    assert ok
    assert counts == _counts()
    assert _fx(row) == converted

    # A backfill over the window recomputes, and gets the same rows from the same rates.
    # Nothing changed, so nothing is counted as converted.
    FxRate.objects.filter(date=FRI, currency="EUR").update(rate=Decimal("0.83415"))
    ok, counts = _run(_no_fetch(), MON, since=FRI - timedelta(days=3), until=MON)
    assert ok
    assert counts == _counts()
    assert _fx(row) == converted
    assert _fx(same) == (-999, "GBP", None, "none")


def test_a_windowed_rerun_counts_only_the_rows_it_changes() -> None:
    acc = _account()
    window = {"since": FRI - timedelta(days=3), "until": MON}
    ecb = [_txn(acc, -1250, "EUR", FRI), _txn(acc, -2500, "EUR", FRI)]
    same = [_txn(acc, -999, "GBP", FRI), _txn(acc, -500, "GBP", FRI)]
    snaps = [
        BalanceSnapshotFactory.create(account=a, as_of=FRI, amount=100000, currency=a.currency)
        for a in (_account("EUR"), _account("GBP"))
    ]
    _seed("EUR", "GBP", "0.8341500000", FRI - timedelta(days=7), MON)
    assert _run(_no_fetch(), MON, **window) == (True, _counts(converted_same=3, converted_ecb=3))
    assert _run(_no_fetch(), MON, **window) == (True, _counts())

    # One row of each kind drifts; only those are rewritten and counted.
    Transaction.objects.filter(id=ecb[0].id).update(amount_reporting=-1)
    Transaction.objects.filter(id=same[0].id).update(fx_source="")
    BalanceSnapshot.objects.filter(id=snaps[0].id).update(amount_reporting=1)
    assert _run(_no_fetch(), MON, **window) == (True, _counts(converted_same=1, converted_ecb=2))
    assert _fx(ecb[0]) == (-1043, "GBP", Decimal("0.8341500000"), "ecb")
    assert _fx(same[0]) == (-999, "GBP", None, "none")
    snaps[0].refresh_from_db()
    assert snaps[0].amount_reporting == 83415


def test_fetch_only_missing_days() -> None:
    acc = _account()
    thu = date(2026, 11, 26)
    row = _txn(acc, 1000, "EUR", thu)
    # Cached: Thu 19th, Fri 20th and Thu 26th. Missing: Mon 23rd to Wed 25th.
    for day in (date(2026, 11, 19), FRI, thu):
        FxRateFactory.create(date=day, currency="EUR", quote_currency="GBP", rate=Decimal("0.83"))
    days = [MON, date(2026, 11, 24), date(2026, 11, 25)]
    frankfurter = Frankfurter(
        [q for d in days for q in (_quote(d, "GBP", "0.84"), _quote(d, "USD", "1.05"))]
    )
    ok, counts = _run(frankfurter.client(), thu)
    assert ok
    # EUR->GBP and USD->GBP (0.84 / 1.05 = 0.8) on each of the three missing days.
    assert counts == _counts(converted_ecb=1, rates_written=6)
    assert len(frankfurter.requests) == 1
    assert dict(frankfurter.requests[0].url.params) == {
        "from": "2026-11-23",
        "to": "2026-11-25",
        "base": "EUR",
        "providers": "ecb",
    }
    assert FxRate.objects.get(date=MON, currency="USD", quote_currency="GBP").rate == Decimal(
        "0.8000000000"
    )
    assert _fx(row) == (830, "GBP", Decimal("0.8300000000"), "ecb")  # 1000 * 0.83
    # Everything cached now: no request.
    assert ensure_rates(_no_fetch(), FRI - timedelta(days=1), thu) == 0


def test_fetch_stops_at_today() -> None:
    acc = _account()
    _txn(acc, 1000, "EUR", MON + timedelta(days=3))  # booked after "today"
    frankfurter = Frankfurter()
    ok, counts = _run(frankfurter.client(), MON)
    assert ok
    assert counts == _counts(waiting=1)
    assert [dict(r.url.params)["to"] for r in frankfurter.requests] == ["2026-11-23"]
    assert [dict(r.url.params)["from"] for r in frankfurter.requests] == ["2026-11-19"]


def test_frankfurter_down_fails_stage_but_converts_same_currency_rows(
    caplog: pytest.LogCaptureFixture,
) -> None:
    acc = _account()
    gbp = _txn(acc, -500, "GBP", FRI)
    eur = _txn(acc, -1250, "EUR", FRI)
    frankfurter = Frankfurter(status=503)
    with caplog.at_level(logging.INFO):
        ok, counts = _run(frankfurter.client(), MON)
    assert not ok
    assert counts == _counts(converted_same=1, waiting=1)
    assert _fx(gbp) == (-500, "GBP", None, "none")
    assert _fx(eur) == (None, "", None, "")
    errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert [r.getMessage() for r in errors] == [
        "fx rate fetch failed: provider_unavailable (status 503)"
    ]
    logged = " ".join(r.getMessage() for r in caplog.records if r.levelno >= logging.INFO)
    assert "1250" not in logged
    assert "500" not in logged.replace("503", "")
    assert "synthetic outage" not in logged


def test_snapshots_converted_too() -> None:
    acc = _account("EUR")
    eur = BalanceSnapshotFactory.create(account=acc, as_of=FRI, amount=100000, currency="EUR")
    gbp = BalanceSnapshotFactory.create(account=acc, as_of=SAT, amount=5000, currency="GBP")
    sat = BalanceSnapshotFactory.create(
        account=_account("EUR"), as_of=SAT, amount=-2000, currency="EUR"
    )
    _seed("EUR", "GBP", "0.83415", FRI - timedelta(days=7), FRI)
    ok, counts = _run(_no_fetch(), SAT)
    assert ok
    # Saturday's EUR balance waits: nothing is published for Saturday or later yet.
    assert counts == _counts(converted_same=1, converted_ecb=1, waiting=1)
    for snap in (eur, gbp, sat):
        snap.refresh_from_db()
    assert (eur.amount_reporting, eur.reporting_currency) == (83415, "GBP")  # 100000 * 0.83415
    assert (gbp.amount_reporting, gbp.reporting_currency) == (5000, "GBP")
    assert (sat.amount_reporting, sat.reporting_currency) == (None, "")


def test_only_the_named_connections_are_converted() -> None:
    mine, other = _account(), _account()
    mine_rows = [_txn(mine, -100, "GBP", FRI), _txn(mine, -1250, "EUR", FRI)]
    other_rows = [_txn(other, -100, "GBP", FRI), _txn(other, -1250, "EUR", FRI)]
    other_snap = BalanceSnapshotFactory.create(account=other, as_of=FRI, amount=100, currency="GBP")
    _seed("EUR", "GBP", "0.83415", FRI - timedelta(days=7), MON)
    ok, counts = _run(_no_fetch(), MON, connection_ids=(mine.connection_id,))
    assert ok
    assert counts == _counts(converted_same=1, converted_ecb=1)
    assert [_fx(r)[0] for r in mine_rows] == [-100, -1043]
    assert [_fx(r)[0] for r in other_rows] == [None, None]
    other_snap.refresh_from_db()
    assert other_snap.amount_reporting is None


def test_a_windowed_run_still_converts_unconverted_rows_before_the_window() -> None:
    mine, other = _account(), _account()
    old = FRI - timedelta(days=3)  # Tuesday, before the window
    before = _txn(mine, -1250, "EUR", old)
    in_window = _txn(mine, -1250, "EUR", FRI)
    done = _txn(mine, -100, "GBP", old, amount_reporting=-100, reporting_currency="GBP")
    foreign_before = _txn(other, -1250, "EUR", old)
    snap = BalanceSnapshotFactory.create(account=mine, as_of=old, amount=100000, currency="EUR")
    _seed("EUR", "GBP", "0.83415", old - timedelta(days=7), MON)
    ok, counts = _run(_no_fetch(), MON, connection_ids=(mine.connection_id,), since=FRI, until=MON)
    assert ok
    assert counts == _counts(converted_ecb=3)
    assert [_fx(r)[0] for r in (before, in_window, done)] == [-1043, -1043, -100]
    snap.refresh_from_db()
    assert snap.amount_reporting == 83415
    # Another connection's unconverted row is out of scope, window or not.
    assert _fx(foreign_before)[0] is None


# --- wiring -------------------------------------------------------------------------------


def test_fx_stage_fetches_with_its_own_client(monkeypatch: pytest.MonkeyPatch) -> None:
    acc = _account()
    row = _txn(acc, -1250, "EUR", FRI)
    frankfurter = Frankfurter([_quote(d, "GBP", "0.83415") for d in _weekdays(FRI, MON)])
    monkeypatch.setattr(timezone, "localdate", lambda: MON)
    result = FxStage(http_factory=frankfurter.client).run(StageContext())
    assert result.name == "fx"
    assert result.ok
    assert len(frankfurter.requests) == 1
    assert _fx(row) == (-1043, "GBP", Decimal("0.8341500000"), "ecb")


def test_fx_rates_task_fetches_the_last_14_days(monkeypatch: pytest.MonkeyPatch) -> None:
    frankfurter = Frankfurter([_quote(FRI, "GBP", "0.83415")])
    monkeypatch.setattr(timezone, "localdate", lambda: MON)
    result = FxRatesTask(http_factory=frankfurter.client).run(StageContext())
    assert result.ok
    assert dict(result.counts) == {"rates_written": 1}
    params = dict(frankfurter.requests[0].url.params)
    assert (params["from"], params["to"]) == ("2026-11-09", "2026-11-23")


def test_fx_rates_task_fails_when_frankfurter_is_down(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(timezone, "localdate", lambda: MON)
    result = FxRatesTask(http_factory=Frankfurter(status=502).client).run(StageContext())
    assert not result.ok
    assert dict(result.counts) == {"rates_written": 0}
    assert [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR] == [
        "fx rate fetch failed: provider_unavailable (status 502)"
    ]


def test_stage_lists_use_the_fx_stage_and_daily_task() -> None:
    assert [type(s) for s in stages.SYNC_STAGES if s.name == "fx"] == [FxStage]
    assert [type(s) for s in stages.DAILY_TASKS if s.name == "fx_rates"] == [FxRatesTask]


_FX_MODULES = [
    "ledger/services/fx.py",
    "ledger/domain/fx.py",
    "connections/connectors/frankfurter.py",
]


def _is_iso_code(text: str) -> bool:
    if re.fullmatch(r"[A-Z]{3}", text) is None:
        return False
    try:
        Currency(text)
    except ValueError:
        return False
    return True


@pytest.mark.parametrize("path", _FX_MODULES)
def test_no_fx_module_names_a_target_currency(path: str) -> None:
    """EUR is the ECB's base, so it may appear; any other code would be a hardcoded target."""
    tree = ast.parse((ROOT / path).read_text())
    named = sorted(
        node.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant) and isinstance(node.value, str)
        if _is_iso_code(node.value) and node.value != "EUR"
    )
    assert named == []


def test_the_currency_scan_is_not_hollow() -> None:
    assert _is_iso_code("GBP")
    assert not _is_iso_code("ecb")
    assert not _is_iso_code("ABC")


# --- lock order (#348) ----------------------------------------------------------------------


class _Undo(Exception):
    pass


def test_the_stage_locks_every_row_it_converts_in_one_statement_debits_first() -> None:
    """Rows locked as each update reaches them come in no set order, and can deadlock
    against an edit that locks the same rows debits first (`ledger.locking`). A credit
    has the lowest id here, and there is a row for each way of converting."""
    acc = _account()
    salary = _txn(acc, 2500, "GBP", FRI)
    same = _txn(acc, -4567, "GBP", FRI)
    card = _txn(acc, -1250, "EUR", FRI, original_amount=-1000, original_currency="GBP")
    foreign = _txn(acc, -1250, "EUR", FRI)
    _txn(acc, -100, "GBP", FRI, amount_reporting=-100, reporting_currency="GBP", fx_source="none")
    _seed("EUR", "GBP", "0.8", FRI - timedelta(days=7), MON)

    counts: dict[str, int] = {}
    # Rolled back, so the lock query can be run again on the rows it saw.
    with (
        CaptureQueriesContext(connection) as ctx,
        contextlib.suppress(_Undo),
        transaction.atomic(),
    ):
        _, counts = _run(_no_fetch(), MON)
        raise _Undo
    assert counts == _counts(converted_same=2, converted_card=1, converted_ecb=1)

    rows = row_locks(ctx.captured_queries)
    assert len(rows) == 1, rows
    assert re.search(DEBITS_FIRST_LOCK, rows[0]), rows[0]
    assert rows_locked_by(rows[0]) == {salary.id, same.id, card.id, foreign.id}


def test_a_row_needing_a_rate_only_after_the_lock_waits_for_the_next_run() -> None:
    """Converting it would lock it late, after rows locked in order, so it is left."""
    acc = _account()
    _txn(acc, -4567, "GBP", FRI)  # something to lock
    late = _txn(
        acc, -300, "GBP", FRI, amount_reporting=-300, reporting_currency="GBP", fx_source="none"
    )

    def unconvert() -> None:
        Transaction.objects.filter(id=late.id).update(
            amount_reporting=None, reporting_currency="", fx_source=""
        )

    with after_row_lock(unconvert):
        _, counts = _run(_no_fetch(), MON)
    assert counts == _counts(converted_same=1)
    assert _fx(late) == (None, "", None, "")

    _, counts = _run(_no_fetch(), MON)
    assert counts == _counts(converted_same=1)
    assert _fx(late) == (-300, "GBP", None, "none")
