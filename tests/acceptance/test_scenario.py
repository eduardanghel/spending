"""The synthetic month on staging: normalise, balances and currency conversion against
hand-computed results.

The converted amounts come from rates the scenario seeds, so FX never reaches the network.
The scenario brings its own throwaway banks and deletes them afterwards, so it never
depends on what staging holds. Its values are synthetic, so failures may print them.
"""

import os
from collections.abc import Iterator
from dataclasses import dataclass

import pytest
from django.db.backends.base.base import BaseDatabaseWrapper

from tests.acceptance.scenario import (
    SCENARIO_DIR,
    Scenario,
    failed_stages,
    leftovers,
    load_expected,
    no_network_fx,
    pair_mismatches,
    pairs_touching,
    pending_rule_problems,
    reporting_mismatch,
    round_1_problems,
    scenario,
    snapshot_mismatches,
    state,
    transaction_mismatches,
)

EXPECTED = load_expected(SCENARIO_DIR / "expected.json")


@dataclass(frozen=True)
class Month:
    sc: Scenario
    failed: list[str]
    round_1: list[str]


@pytest.fixture(scope="module")
def month(db_connection: BaseDatabaseWrapper) -> Iterator[Month]:
    """Both ingest rounds, run once for this module; the rows go when it ends."""
    if os.environ.get("ENVIRONMENT") == "prod":
        pytest.skip("the synthetic scenario writes rows, so it never runs on prod")
    path = SCENARIO_DIR / "scenario.json"
    if why := reporting_mismatch(path):
        pytest.skip(why)
    with scenario(path, stage_overrides={"fx": no_network_fx()}) as sc:
        first = sc.run_round(1)
        round_1 = round_1_problems(sc, EXPECTED)
        second = sc.run_round(2)
        yield Month(sc, failed_stages([*first, *second]), round_1)
    # Nothing of the scenario is left, including a trip its rows made when staging has a
    # Residence. An emptied trip would be deleted by the next unscoped sync and muddy its counts.
    assert leftovers(sc) == {}, "the scenario left rows or emptied trips behind"


def test_scenario_normalises_as_expected(month: Month) -> None:
    assert month.failed == []
    assert month.round_1 == []
    assert transaction_mismatches(month.sc, EXPECTED) == []
    assert snapshot_mismatches(month.sc, EXPECTED) == []
    # Rows 15 and 16: exactly one booked row 15, and no row 16.
    assert pending_rule_problems(month.sc) == []


def test_scenario_pairs(month: Month) -> None:
    # Rows 8, 9 and 12 pair, all by the auto matcher. Rows 13 (6 days apart) and 14
    # (three legs, ambiguous) never do.
    assert pair_mismatches(month.sc, EXPECTED) == []
    assert pairs_touching(month.sc, [13, 14], EXPECTED) == []


def test_scenario_kinds_and_reasons(month: Month) -> None:
    # Every row's flow_kind, review_reason and needs_review, as in expected.json.
    assert transaction_mismatches(month.sc, EXPECTED) == []
    wanted = {"flow_kind", "review_reason", "needs_review"}
    assert all(wanted <= want.keys() for want in EXPECTED["transactions"].values())


def test_scenario_totals(month: Month) -> None:
    from datetime import date

    from ledger.selectors import reconcile

    want = EXPECTED["totals"]
    result = reconcile(date(2010, 3, 1), date(2010, 3, 12), connection_ids=month.sc.connection_ids)
    got = {k: getattr(result.overall, k) for k in want}
    assert got == want
    by_account = {a.account_id: a for a in result.accounts}
    drift = {key: by_account[pk].drift for key, pk in month.sc.account_ids.items()}
    assert drift == EXPECTED["drift"]


def test_scenario_canary_marker(month: Month) -> None:
    # The verifier checks that this token, reversed here so the marker itself can't match,
    # appears in no staging log entry.
    print("canary(reversed)=" + month.sc.canary[::-1])


def test_scenario_rerun_changes_nothing(month: Month) -> None:
    before = state(month.sc)
    assert failed_stages(month.sc.rerun_stages()) == []
    assert state(month.sc) == before
