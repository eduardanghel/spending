"""Runs the synthetic month on the CI database, so the staging scenario is proven first."""

import logging
from datetime import date
from decimal import Decimal
from typing import Any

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
    scenario_trips,
    snapshot_mismatches,
    state,
    transaction_mismatches,
    trip_mismatches,
)
from tests.factories import (
    AccountFactory,
    BalanceSnapshotFactory,
    ConnectionFactory,
    InstitutionFactory,
    NotificationFactory,
    ResidenceFactory,
    TransactionFactory,
    TripFactory,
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
        assert trip_mismatches(sc, EXPECTED) == []
        trip_ids = set(scenario_trips(sc).values_list("id", flat=True))
        assert len(trip_ids) == 1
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
    assert not Trip.objects.filter(id__in=trip_ids).exists()
    # The Residence the scenario made for its days went with it.
    assert not Residence.objects.exists()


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
        # A trip with the wrong end, or none at all, is reported too.
        assert trip_mismatches(sc, EXPECTED) == []
        scenario_trips(sc).update(end=date(2010, 3, 7))
        assert any("r10, r11" in p and "end" in p for p in trip_mismatches(sc, EXPECTED))
        scenario_trips(sc).delete()
        assert any("r10, r11" in p and "missing" in p for p in trip_mismatches(sc, EXPECTED))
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
    institution = InstitutionFactory.create(name=name, connector_type="banksync")
    connection = ConnectionFactory.create(
        institution=institution, external_id=external_id, status=Connection.Status.PENDING
    )
    account = AccountFactory.create(connection=connection, external_id="acc_1")
    TransactionFactory.create(account=account, booked_on=date(2010, 1, 5), amount=-100)
    BalanceSnapshotFactory.create(
        account=account,
        as_of=date(2010, 1, 5),
        amount=100,
        amount_reporting=100,
        reporting_currency="GBP",
    )
    NotificationFactory.create(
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


def test_a_killed_runs_residence_is_deleted_first() -> None:
    _bank("Acceptance A deadbeef", "acceptance-deadbeef-A")
    ResidenceFactory.create(country="GB", since=date(2010, 3, 1))  # what the run made
    with scenario(SCENARIO) as sc:
        # The run made its own again, rather than take the stale one for Eddie's.
        assert sc._residence_id == Residence.objects.get().id
    assert not Residence.objects.exists()


def test_a_residence_is_kept_when_no_run_was_killed() -> None:
    kept = ResidenceFactory.create(country="GB", since=date(2010, 3, 1))
    with scenario(SCENARIO) as sc:
        assert sc._residence_id is None
    assert list(Residence.objects.all()) == [kept]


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


def _scenario_trip(sc: Scenario) -> Trip:
    """The one trip the scenario's foreign days make, through the real trips stage."""
    assert failed_stages(sc.run_round(1)) == []
    trip: Trip = scenario_trips(sc).get()
    return trip


def test_a_trip_that_held_only_scenario_rows_is_deleted() -> None:
    with scenario(SCENARIO, stage_overrides={"fx": no_network_fx()}) as sc:
        trip = _scenario_trip(sc)
        assert trip.source == Trip.Source.AUTO
    assert not Trip.objects.filter(id=trip.id).exists()
    assert leftovers(sc) == {}


def test_a_trip_that_also_holds_other_rows_is_kept() -> None:
    other = _bank("Synthetic Bank", "bid-1")
    with scenario(SCENARIO, stage_overrides={"fx": no_network_fx()}) as sc:
        shared = _scenario_trip(sc)
        Transaction.objects.filter(account__connection=other).update(trip=shared)
    assert Trip.objects.filter(id=shared.id).exists()
    assert Transaction.objects.get(account__connection=other).trip_id == shared.id
    assert leftovers(sc) == {}


def _foreign_spend(connection: Connection, days: list[date]) -> list[int]:
    account = Account.objects.get(connection=connection)
    return [
        TransactionFactory.create(
            account=account,
            dedupe_hash=f"foreign-{day}",
            booked_on=day,
            amount=-700,
            country="FR",
            flow_kind="spend",
        ).id
        for day in days
    ]


def test_a_shared_trip_is_left_as_the_next_sync_would_leave_it() -> None:
    """Without the scenario's rows, the shared trip runs 03-06 to 03-07 in France only.

    The cleanup puts it there, so the next unscoped trips run has nothing to update.
    """
    ResidenceFactory.create(country="GB", since=date(2000, 1, 1))
    other = _bank("Synthetic Bank", "bid-1")
    mine = _foreign_spend(other, [date(2010, 3, 6), date(2010, 3, 7)])
    with scenario(SCENARIO, stage_overrides={"fx": no_network_fx()}) as sc:
        shared = _scenario_trip(sc)
        assert (shared.start, shared.end, shared.countries) == (
            date(2010, 3, 5),
            date(2010, 3, 6),
            ["FR", "RO"],
        )
        Transaction.objects.filter(id__in=mine).update(trip=shared)
    assert leftovers(sc) == {}
    shared.refresh_from_db()
    assert (shared.source, shared.start, shared.end, shared.countries) == (
        Trip.Source.AUTO,
        date(2010, 3, 6),
        date(2010, 3, 7),
        ["FR"],
    )
    after = TripsStage().run(StageContext())
    assert after.counts["trips_updated"] == 0, after.counts
    assert Residence.objects.count() == 1  # Eddie's, kept


def test_a_residence_already_covering_the_days_is_kept() -> None:
    kept = ResidenceFactory.create(country="GB", since=date(2005, 6, 1))
    with scenario(SCENARIO, stage_overrides={"fx": no_network_fx()}) as sc:
        assert Residence.objects.get() == kept
        assert _scenario_trip(sc).countries == ["FR", "RO"]
    assert list(Residence.objects.all()) == [kept]
    assert leftovers(sc) == {}


@pytest.mark.parametrize(
    "residences",
    [
        [("FR", date(2005, 6, 1))],  # another home throughout
        [("GB", date(2005, 6, 1)), ("FR", date(2010, 3, 8))],  # a move mid-scenario
        [("GB", date(2010, 3, 8))],  # no home for the first days
    ],
)
def test_a_residence_with_another_home_fails_the_scenario(
    residences: list[tuple[str, date]],
) -> None:
    for country, since in residences:
        ResidenceFactory.create(country=country, since=since)
    with (
        pytest.raises(pytest.fail.Exception, match="the scenario's trips need GB"),
        scenario(SCENARIO),
    ):
        pass
    assert Residence.objects.count() == len(residences)
    assert not Institution.objects.exists()


def test_a_manual_trip_is_never_deleted() -> None:
    with scenario(SCENARIO, stage_overrides={"fx": no_network_fx()}) as sc:
        trip = _scenario_trip(sc)
        Trip.objects.filter(id=trip.id).update(source=Trip.Source.MANUAL)
    assert Trip.objects.filter(id=trip.id).exists()
    # Kept, but holding nothing now, so the teardown check fails on it.
    assert leftovers(sc) == {"emptied_trips": 1}


def test_leftovers_reports_a_trip_the_cleanup_emptied() -> None:
    """The teardown check isn't hollow: a scenario trip left holding nothing is reported."""
    with scenario(SCENARIO, stage_overrides={"fx": no_network_fx()}) as sc:
        trip = _scenario_trip(sc)
    # Put it back as if the cleanup had missed it. Its rows are gone, so it's empty.
    TripFactory.create(id=trip.id, name="Left", start=date(2010, 3, 4), source="auto")
    assert leftovers(sc) == {"emptied_trips": 1}


def test_leftovers_reports_a_residence_the_cleanup_left() -> None:
    with scenario(SCENARIO) as sc:
        made = Residence.objects.get()
    assert sc._residence_id == made.id
    ResidenceFactory.create(id=made.id, country="GB", since=made.since)
    assert leftovers(sc) == {"residence": 1}


def test_a_killed_runs_trips_are_deleted_first() -> None:
    stale = _bank("Acceptance A deadbeef", "acceptance-deadbeef-A")
    kept = _bank("Synthetic Bank", "bid-1")
    stale_trip = TripFactory.create(name="Stale", start=date(2010, 1, 5), source="auto")
    kept_trip = TripFactory.create(name="Kept", start=date(2010, 1, 5), source="auto")
    Transaction.objects.filter(account__connection=stale).update(trip=stale_trip)
    Transaction.objects.filter(account__connection=kept).update(trip=kept_trip)

    with scenario(SCENARIO):
        assert not Trip.objects.filter(id=stale_trip.id).exists()
        assert Trip.objects.filter(id=kept_trip.id).exists()


# --- teardown runs every step, and never hides the test's own error ------------------------


class _FailingDelete:
    def delete(self) -> None:
        from django.db import DatabaseError

        raise DatabaseError("synthetic delete failure")


@pytest.fixture
def transaction_delete_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    """The cleanup's delete of the scenario's transactions raises. The stages' own deletes,
    and the cleanup's other steps, still work."""
    import tests.acceptance.scenario as module

    real = module._scenario_rows

    def rows(*args: Any) -> dict[str, Any]:
        found: dict[str, Any] = real(*args)
        found["transactions"] = _FailingDelete()
        return found

    monkeypatch.setattr(module, "_scenario_rows", rows)


@pytest.mark.usefixtures("transaction_delete_fails")
def test_a_failed_row_delete_still_removes_the_residence_and_keeps_the_tests_error() -> None:
    with (
        pytest.raises(RuntimeError, match="the test's own failure") as raised,
        scenario(SCENARIO, stage_overrides={"fx": no_network_fx()}) as sc,
    ):
        sc.run_round(1)
        raise RuntimeError("the test's own failure")
    assert not Residence.objects.exists()
    # The cleanup's failure is reported after the test's own error, not instead of it.
    notes = "\n".join(getattr(raised.value, "__notes__", []))
    assert "delete transactions" in notes and "synthetic delete failure" in notes


@pytest.mark.usefixtures("transaction_delete_fails")
def test_a_failed_row_delete_fails_a_passing_test_after_every_step_ran(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import tests.acceptance.scenario as module

    settled: list[set[int]] = []
    monkeypatch.setattr(module, "_settle_shared_trips", settled.append)
    with (
        pytest.raises(ExceptionGroup, match="the scenario's cleanup failed") as raised,
        scenario(SCENARIO, stage_overrides={"fx": no_network_fx()}) as sc,
    ):
        trip = _scenario_trip(sc)
    failed = raised.value.exceptions
    # The first failure is ours. The ones after it are rows that can't go while it stays.
    assert str(failed[0]) == "synthetic delete failure"
    assert "delete transactions" in "\n".join(getattr(failed[0], "__notes__", []))
    monkeypatch.undo()  # `leftovers` reads the real rows
    # Every later step still ran: the rates, the Residence and the trip settling.
    assert "fx_rates" not in leftovers(sc)
    assert not Residence.objects.exists()
    assert settled == [{trip.id}]


@pytest.mark.usefixtures("transaction_delete_fails")
def test_a_failed_cleanup_is_not_hidden_by_a_skip() -> None:
    with (
        pytest.raises(ExceptionGroup, match="the scenario's cleanup failed"),
        scenario(SCENARIO),
    ):
        pytest.skip("nothing to check here")


def test_a_clean_run_reports_no_cleanup_failure() -> None:
    with scenario(SCENARIO) as sc:
        pass
    assert leftovers(sc) == {}


# --- the temporary Residence is marked, so a killed run's is found without its banks --------


def _killed_runs_home() -> Residence:
    """What a run killed after `_ensure_home`, but before it made any bank, leaves."""
    from tests.acceptance.scenario import _ensure_home

    data = load_expected(SCENARIO)
    made = _ensure_home(data, "deadbeef")
    assert made is not None
    return Residence.objects.get(id=made)


def test_a_killed_runs_residence_with_no_banks_is_deleted_first() -> None:
    stale = _killed_runs_home()
    assert not Connection.objects.exists()
    with scenario(SCENARIO) as sc:
        # Not taken for Eddie's: the run made its own again.
        assert sc._residence_id is not None and sc._residence_id != stale.id
        assert list(Residence.objects.values_list("id", flat=True)) == [sc._residence_id]
    assert not Residence.objects.exists()
    assert leftovers(sc) == {}
    assert not Institution.objects.exists()  # no marker left either


def test_leftovers_reports_a_marked_residence() -> None:
    with scenario(SCENARIO) as sc:
        pass
    _killed_runs_home()
    assert leftovers(sc) == {"marked_residences": 1}


def test_a_marker_never_deletes_a_residence_of_another_date() -> None:
    from tests.acceptance.scenario import RESIDENCE_MARKER

    kept = Residence.objects.create(country="GB", since=date(2005, 6, 1))
    Institution.objects.create(
        name=f"{RESIDENCE_MARKER}deadbeef", connector_type="manual", notes=str(kept.id)
    )
    with scenario(SCENARIO) as sc:
        assert sc._residence_id is None
    assert list(Residence.objects.all()) == [kept]
    assert leftovers(sc) == {}


# --- the scenario never builds the categoriser model -----------------------------------------


def test_the_scenario_builds_no_model_even_when_one_is_configured(
    monkeypatch: pytest.MonkeyPatch, settings: Any
) -> None:
    import ledger.categoriser

    settings.CATEGORISER_MODEL = "configured-model"

    def refuse(**_: Any) -> None:
        pytest.fail("the scenario built the categoriser model")

    monkeypatch.setattr(ledger.categoriser, "VertexCategoriser", refuse)
    with scenario(SCENARIO, stage_overrides={"fx": no_network_fx()}) as sc:
        results = sc.run_round(1)
    assert failed_stages(results) == []
    categorise = next(r for r in results if r.name == "categorise")
    assert categorise.counts["disabled_review"] > 0  # it ran, with the model off


def test_an_injected_no_model_categorise_counts_its_runs() -> None:
    from tests.acceptance.scenario import NoModelCategorise, model_use

    categorise = NoModelCategorise()
    overrides = {"fx": no_network_fx(), "categorise": categorise}
    with scenario(SCENARIO, stage_overrides=overrides) as sc:
        results = [*sc.run_round(1), *sc.run_round(2)]
    assert categorise.runs == 2
    assert model_use(results) == []


def test_model_use_reports_a_model_call() -> None:
    from tests.acceptance.scenario import model_use

    asked = StageResult("categorise", ok=True, counts={"model_applied": 3, "disabled_review": 0})
    off = StageResult("categorise", ok=True, counts={"model_applied": 0, "disabled_review": 4})
    assert model_use([off, asked]) == ["model_applied=3"]
