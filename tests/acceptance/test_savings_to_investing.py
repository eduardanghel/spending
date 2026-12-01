"""An unpaired outflow from savings to an investing institution, on the deployed stack.

The flow stage gives such a row `saving_investing`: money moving between two wealth
accounts, so it changes neither spend nor saved in the month summary (issue #342). The
investing institution is a synthetic broker, which the stage treats as investing because
every account it holds is a broker. The rows are booked in a month long before any real
data, and the test holds the sync lock so no sync touches them. Messages carry ids and
amounts only.
"""

import datetime as dt
from typing import Any

import pytest

from tests.acceptance.conftest import Fetch
from tests.acceptance.insights_data import add_transaction, run_stages, synthetic_account

# Its own month: test_currency_validation uses 2001-11, test_admin 2001-09.
MONTH = dt.date(2001, 10, 1)

pytestmark = pytest.mark.usefixtures("sync_lock")


def _summary(fetch: Fetch, token: str) -> dict[str, Any]:
    resp = fetch(
        f"/api/v1/summary?month={MONTH:%Y-%m}", headers={"Authorization": f"Bearer {token}"}
    )
    assert resp.status == 200, f"/summary got {resp.status}"
    body = resp.body
    return {
        "spend": body["spend"]["amount"],
        "saved": body["saved"]["amount"],
        "income": body["income"]["amount"],
        "saving_investing": body["moved"]["saving_investing"]["amount"],
    }


def test_savings_outflow_to_an_investing_institution_moves_but_is_not_spent_or_saved(
    fetch: Fetch, api_token: str
) -> None:
    from ledger.models import Transaction
    from ledger.stages import FlowKindStage

    with (
        synthetic_account("Broker", kind="broker") as broker,
        synthetic_account("Savings", kind="savings") as savings,
    ):
        before = _summary(fetch, api_token)
        name = broker.connection.institution.name
        out = add_transaction(
            savings,
            amount=-25000,
            day=MONTH + dt.timedelta(days=4),
            merchant=f"TOP UP {name.upper()} ISA",
            flow_kind="",  # as ingest leaves it, so the real flow stage decides
        )

        run_stages(savings.connection_id, FlowKindStage())

        row = Transaction.objects.get(id=out.id)
        assert (row.flow_kind, row.review_reason) == ("saving_investing", ""), (
            f"row {out.id} got {row.flow_kind!r} / {row.review_reason!r}"
        )
        after = _summary(fetch, api_token)
        assert after["spend"] == before["spend"], (before, after)
        assert after["saved"] == before["saved"], (before, after)
        assert after["income"] == before["income"], (before, after)
        # The row is in the month: it shows in `moved`, so the two checks above mean something.
        assert after["saving_investing"] == before["saving_investing"] - 25000, (before, after)
