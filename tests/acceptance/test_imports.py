"""Statement imports on staging: the MT940 fixtures through the import service and every
stage after it, and the admin import page behind IAP.

The rows go into a throwaway file institution that is deleted afterwards. The fixtures are
synthetic, so failures may print their values.
"""

import os
from datetime import date
from typing import Any

import pytest
from django.db.backends.base.base import BaseDatabaseWrapper

from tests.acceptance.conftest import Fetch
from tests.acceptance.scenario import failed_stages
from tests.acceptance.statements import (
    NOW,
    STATEMENTS_DIR,
    Throwaway,
    statement_account_ids,
    throwaway_import,
)

_VOLATILE = frozenset({"created_at", "updated_at"})


def _state(throwaway: Throwaway) -> dict[str, list[tuple[Any, ...]]]:
    """Every column a stage may write on the import's rows and snapshots (ids included)."""
    state = {}
    for kind in ("transactions", "snapshots", "transfer_pairs", "refund_links"):
        qs = throwaway.rows()[kind]
        names = [f.attname for f in qs.model._meta.concrete_fields if f.name not in _VOLATILE]
        state[kind] = list(qs.order_by("id").values_list(*names))
    return state


def test_mt940_import_on_staging(db_connection: BaseDatabaseWrapper) -> None:
    from ledger.pipeline import Stage, StageContext
    from ledger.services.imports import import_statement
    from ledger.stages import FlowKindStage, FxStage, NormaliseStage, TransfersStage

    if os.environ.get("ENVIRONMENT") == "prod":
        pytest.skip("the import check writes rows, so it never runs on prod")
    statement = (STATEMENTS_DIR / "statement.mt940").read_bytes()
    overlap = (STATEMENTS_DIR / "overlap.mt940").read_bytes()
    keys = statement_account_ids("statement.mt940", statement)

    with throwaway_import(keys) as throwaway:
        first = import_statement(
            filename="statement.mt940",
            data=statement,
            new_institution=throwaway.institution,
            now=NOW,
        )
        assert not first.already_imported, first
        ctx = StageContext(connection_ids=(first.connection_id,))
        # The inline normalise is skipped if a sync held the lock, so run the stage too.
        assert failed_stages([NormaliseStage().run(ctx)]) == []
        rows = throwaway.rows()
        txns = rows["transactions"]
        assert sorted(txns.values_list("external_id", flat=True)) == [
            f"REF000{n}" for n in range(1, 6)
        ]
        snapshots = list(rows["snapshots"].values_list("as_of", "amount", "currency"))
        assert snapshots == [(date(2026, 10, 31), 314985, "CHF")]

        again = import_statement(
            filename="statement.mt940", data=statement, connection_id=first.connection_id, now=NOW
        )
        assert again.already_imported, again
        assert again.record_id is None

        # No connection named: the file's account is already known, so it finds its home.
        more = import_statement(filename="overlap.mt940", data=overlap, now=NOW)
        assert (more.already_imported, more.connection_id) == (False, first.connection_id)
        assert more.counts["duplicates"] == 3, more.counts
        assert failed_stages([NormaliseStage().run(ctx)]) == []
        assert txns.count() == 6
        assert txns.filter(external_id="REF0006").count() == 1

        later: list[Stage] = [FxStage(), TransfersStage(), FlowKindStage()]
        assert failed_stages([stage.run(ctx) for stage in later]) == []
        unconverted = list(
            txns.filter(amount_reporting__isnull=True).values_list("external_id", "booked_on")
        )
        assert unconverted == []

        before = _state(throwaway)
        rerun = NormaliseStage().run(
            StageContext(connection_ids=ctx.connection_ids, since=date(2026, 10, 1))
        )
        assert failed_stages([rerun]) == []
        assert rerun.counts["records"] == 2, rerun.counts
        assert _state(throwaway) == before

    assert throwaway.leftovers() == {}


def test_import_page_behind_iap(fetch: Fetch, admin_url: str) -> None:
    resp = fetch(admin_url + "/admin/ledger/transaction/import/", follow_redirects=False)
    headers = {k.lower(): v for k, v in resp.headers.items()}
    if resp.status == 302:
        assert "accounts.google.com" in headers.get("location", "")
    else:
        source = "IAP" if headers.get("x-goog-iap-generated-response") else "the service"
        assert resp.status in (401, 403), (
            f"unexpected status {resp.status} from {source}: {str(resp.body)[:200]}"
        )
    assert "Django administration" not in str(resp.body)
