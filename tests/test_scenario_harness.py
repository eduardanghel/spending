"""Runs the synthetic month on the CI database, so the staging scenario is proven first."""

import logging
from datetime import date
from decimal import Decimal

import pytest

from connections.models import Account, BalanceSnapshot, Connection, Institution, RawRecord
from ledger.models import Residence, Transaction, TransferPair, Trip
from ledger.pipeline import StageContext, StageResult
from ledger.stages import TripsStage
from notify.models import Notification
from tests.acceptance.scenario import (
    SCENARIO_DIR,
    Scenario,
    banksync_json,
    failed_stages,
    leftovers,
    load_expected,
    no_network_fx,
    pair_mismatches,
    pairs_touching,
    pending_rule_problems,
    round_1_problems,
    scenario,
    snapshot_mismatches,
    state,
    transaction_mismatches,
)

pytestmark = pytest.mark.django_db(transaction=True)

SCENARIO = SCENARIO_DIR / "scenario.json"
EXPECTED = load_expected(SCENARIO_DIR / "expected.json")


def test_both_rounds_match_expected_and_rerun_changes_nothing() -> None:
    assert not Institution.objects.exists()  # nothing to lean on: it brings its own
    with scenario(SCENARIO, stage_overrides={"fx": no_network_fx()}) as sc:
        assert failed_stages(sc.run_round(1)) == []
        assert round_1_problems(sc, EXPECTED) == []

        assert failed_stages(sc.run_round(2)) == []
        assert transaction_mismatches(sc, EXPECTED) == []
        assert snapshot_mismatches(sc, EXPECTED) == []
        assert pending_rule_problems(sc) == []
        assert pair_mismatches(sc, EXPECTED) == []
        assert pairs_touching(sc, [13, 14], EXPECTED) == []
        # Account A's window is long enough to be served over two pages.
        window = RawRecord.objects.filter(
            connection_id=sc.connection_ids[0], kind="transactions"
        ).latest("fetched_at")
        assert len(window.payload["pages"]) == 2
        canary_row = Transaction.objects.get(account_id=sc.account_ids["C"], external_id="r10")
        assert canary_row.description.endswith(sc.canary)

        before = state(sc)
        assert failed_stages(sc.rerun_stages()) == []
        assert state(sc) == before
    assert leftovers(sc) == {}


def test_mismatches_are_reported() -> None:
    """The comparison isn't hollow: a changed number or a missing row is reported."""
    with scenario(SCENARIO, stage_overrides={"fx": no_network_fx()}) as sc:
        sc.run_round(1)
        sc.run_round(2)
        # r03 is in the reporting currency, so its converted amount must move with it.
        Transaction.objects.filter(account_id=sc.account_ids["A"], external_id="r03").update(
            amount=-321, amount_reporting=-321
        )
        Transaction.objects.filter(account_id=sc.account_ids["B"], external_id="r07").delete()
        problems = transaction_mismatches(sc, EXPECTED)
        assert any("r03" in p and "amount" in p for p in problems)
        assert any("r07" in p and "missing" in p for p in problems)
        # A dropped pair, and a kind that moved, are reported too.
        TransferPair.objects.filter(out_txn__external_id="r08-out").delete()
        Transaction.objects.filter(external_id="r13-out").update(review_reason="")
        assert any("r08-out" in p and "missing" in p for p in pair_mismatches(sc, EXPECTED))
        assert any(
            "r13-out" in p and "review_reason" in p for p in transaction_mismatches(sc, EXPECTED)
        )
    assert leftovers(sc) == {}


class _Boom:
    name = "balances"

    def run(self, ctx: StageContext) -> StageResult:
        raise RuntimeError("synthetic stage failure")


def test_cleanup_runs_when_a_round_fails() -> None:
    with (
        pytest.raises(RuntimeError, match="synthetic stage failure"),
        scenario(SCENARIO, stage_overrides={"balances": _Boom()}) as sc,
    ):
        sc.run_round(1)
    assert leftovers(sc) == {}


def test_unknown_stage_override_is_refused() -> None:
    with (
        pytest.raises(ValueError, match="no_such_stage"),
        scenario(SCENARIO, stage_overrides={"no_such_stage": _Boom()}),
    ):
        pass
    assert not Institution.objects.exists()


def test_mock_sends_amounts_as_bare_numbers() -> None:
    # Real BankSync sends JSON numbers, so the client's Decimal parsing is what's exercised.
    assert banksync_json({"amount": Decimal("-45.67"), "n": [Decimal("0.00")]}) == (
        b'{"amount": -45.67, "n": [0.00]}'
    )


def _bank(name: str, external_id: str) -> Connection:
    institution = Institution.objects.create(name=name, country="GB", connector_type="banksync")
    connection = Connection.objects.create(institution=institution, external_id=external_id)
    account = Account.objects.create(
        connection=connection, external_id="acc_1", name="Synthetic", type="current", currency="GBP"
    )
    Transaction.objects.create(
        account=account, dedupe_hash="h1", booked_on=date(2010, 1, 5), amount=-100, currency="GBP"
    )
    BalanceSnapshot.objects.create(
        account=account,
        as_of=date(2010, 1, 5),
        amount=100,
        currency="GBP",
        amount_reporting=100,
        reporting_currency="GBP",
    )
    Notification.objects.create(
        type=Notification.Type.SYNC_ISSUE, dedupe_key=f"sync_issue:{connection.id}:normalise"
    )
    return connection


def test_leftovers_of_a_killed_run_are_deleted_first() -> None:
    stale = _bank("Acceptance A deadbeef", "acceptance-deadbeef-A")
    plain = _bank("Synthetic Bank", "bid-1")
    lookalike = _bank("Synthetic Other Bank", "acceptance-lookalike")

    with scenario(SCENARIO):
        assert not Connection.objects.filter(id=stale.id).exists()
        assert not Institution.objects.filter(id=stale.institution_id).exists()
        assert not Notification.objects.filter(dedupe_key__startswith=f"sync_issue:{stale.id}:")

    for kept in (plain, lookalike):
        assert Connection.objects.filter(id=kept.id).exists()
        assert Institution.objects.filter(id=kept.institution_id).exists()
        assert Transaction.objects.filter(account__connection=kept).count() == 1
        assert BalanceSnapshot.objects.filter(account__connection=kept).count() == 1
        assert Notification.objects.filter(dedupe_key__startswith=f"sync_issue:{kept.id}:")
    assert Institution.objects.count() == 2


def test_httpx_request_logs_are_quiet_inside_the_scenario() -> None:
    httpx_logger = logging.getLogger("httpx")
    original = httpx_logger.level
    httpx_logger.setLevel(logging.INFO)
    try:
        with scenario(SCENARIO):
            assert httpx_logger.level == logging.WARNING
        assert httpx_logger.level == logging.INFO
    finally:
        httpx_logger.setLevel(original)


def _make_trip(sc: Scenario) -> Trip:
    """Turn three days of the scenario's spend into a trip through the real trips stage.

    The scenario's rows carry no country, so on their own they never make a trip.
    """
    Residence.objects.create(country="GB", since=date(2000, 1, 1))
    Transaction.objects.filter(
        account__connection_id__in=sc.connection_ids,
        flow_kind="spend",
        booked_on__range=(date(2010, 3, 4), date(2010, 3, 6)),
    ).update(country="FR")
    result = TripsStage().run(sc.ctx)
    assert result.counts["trips_created"] == 1, result.counts
    return (
        Trip.objects.filter(transactions__account__connection_id__in=sc.connection_ids)
        .distinct()
        .get()
    )


def test_a_trip_that_held_only_scenario_rows_is_deleted() -> None:
    with scenario(SCENARIO, stage_overrides={"fx": no_network_fx()}) as sc:
        assert failed_stages(sc.run_round(1)) == []
        trip = _make_trip(sc)
        assert trip.source == Trip.Source.AUTO
    assert not Trip.objects.filter(id=trip.id).exists()
    assert leftovers(sc) == {}


def test_a_trip_that_also_holds_other_rows_is_kept() -> None:
    other = _bank("Synthetic Bank", "bid-1")
    with scenario(SCENARIO, stage_overrides={"fx": no_network_fx()}) as sc:
        sc.run_round(1)
        shared = _make_trip(sc)
        Transaction.objects.filter(account__connection=other).update(trip=shared)
    assert Trip.objects.filter(id=shared.id).exists()
    assert Transaction.objects.get(account__connection=other).trip_id == shared.id
    assert leftovers(sc) == {}


def test_a_manual_trip_is_never_deleted() -> None:
    with scenario(SCENARIO, stage_overrides={"fx": no_network_fx()}) as sc:
        sc.run_round(1)
        trip = _make_trip(sc)
        Trip.objects.filter(id=trip.id).update(source=Trip.Source.MANUAL)
    assert Trip.objects.filter(id=trip.id).exists()


def test_leftovers_reports_a_trip_the_cleanup_emptied() -> None:
    """The teardown check isn't hollow: a scenario trip left holding nothing is reported."""
    with scenario(SCENARIO, stage_overrides={"fx": no_network_fx()}) as sc:
        sc.run_round(1)
        trip = _make_trip(sc)
    # Put it back as if the cleanup had missed it. Its rows are gone, so it's empty.
    Trip.objects.create(id=trip.id, name="Left", start=date(2010, 3, 4), source="auto")
    assert leftovers(sc) == {"emptied_trips": 1}


def test_a_killed_runs_trips_are_deleted_first() -> None:
    stale = _bank("Acceptance A deadbeef", "acceptance-deadbeef-A")
    kept = _bank("Synthetic Bank", "bid-1")
    stale_trip = Trip.objects.create(name="Stale", start=date(2010, 1, 5), source="auto")
    kept_trip = Trip.objects.create(name="Kept", start=date(2010, 1, 5), source="auto")
    Transaction.objects.filter(account__connection=stale).update(trip=stale_trip)
    Transaction.objects.filter(account__connection=kept).update(trip=kept_trip)

    with scenario(SCENARIO):
        assert not Trip.objects.filter(id=stale_trip.id).exists()
        assert Trip.objects.filter(id=kept_trip.id).exists()
