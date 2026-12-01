"""The money test for a month of UBS statements: an MT940 account plus its card CSV.

Hand-computed from `tests/fixtures/mt940/README.md` and `tests/fixtures/ubs_card_csv/README.md`
at a CHF to GBP rate of 0.9, so a wrong figure here means a bug in the code, not the test.
"""

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import httpx
import pytest
from django.utils import timezone

from ledger.domain.accounts import as_account_type
from ledger.domain.flow import DEBT_REPAYMENT
from ledger.domain.totals import TotalRow, totals
from ledger.models import Transaction, TransferPair
from ledger.pipeline import StageContext
from ledger.services.imports import import_statement
from ledger.stages import FlowKindStage, FxStage, NormaliseStage, TransfersStage
from tests.factories import FxRateFactory

pytestmark = pytest.mark.django_db

NOW = datetime(2026, 11, 15, 12, 0, tzinfo=UTC)
FIXTURES = Path(__file__).parents[1] / "fixtures"


def _no_network() -> httpx.Client:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"unexpected network call: {request.url.host}")

    return httpx.Client(transport=httpx.MockTransport(refuse))


def test_ubs_month_totals(monkeypatch: pytest.MonkeyPatch) -> None:
    first = import_statement(
        filename="statement.mt940",
        data=(FIXTURES / "mt940" / "statement.mt940").read_bytes(),
        new_institution="UBS",
        now=NOW,
    )
    card = import_statement(
        filename="card.csv",
        data=(FIXTURES / "ubs_card_csv" / "card.csv").read_bytes(),
        connection_id=first.connection_id,
        now=NOW,
    )
    assert card.connection_id == first.connection_id
    assert not card.already_imported

    # The stage looks back a week from the first foreign row (2 Oct), so Friday 25 Sept is
    # needed too. Without a cached rate for every weekday it would ask the ECB.
    monkeypatch.setattr(timezone, "localdate", lambda: date(2026, 10, 31))
    day = date(2026, 9, 25)
    while day <= date(2026, 10, 31):
        FxRateFactory.create(date=day, currency="CHF", quote_currency="GBP", rate=Decimal("0.9"))
        day += timedelta(days=1)

    ctx = StageContext(connection_ids=(first.connection_id,))
    results = [
        NormaliseStage().run(ctx),
        FxStage(http_factory=_no_network).run(ctx),
        TransfersStage().run(ctx),
        FlowKindStage().run(ctx),
    ]
    assert [r.ok for r in results] == [True] * 4, results

    pair = TransferPair.objects.get()
    assert pair.out_txn.external_id == "REF0003"
    assert (pair.out_txn.amount, pair.in_txn.amount) == (-30000, 30000)
    assert pair.in_txn.account != pair.out_txn.account
    assert pair.out_txn.flow_kind == DEBT_REPAYMENT
    assert pair.in_txn.flow_kind == DEBT_REPAYMENT

    rows = [
        TotalRow(
            t.amount_reporting,
            t.reporting_currency,
            t.amount,
            t.flow_kind,
            t.status,
            t.needs_review,
            account_type=as_account_type(t.account.type),
        )
        for t in Transaction.objects.filter(
            booked_on__gte=date(2026, 10, 1), booked_on__lte=date(2026, 10, 31)
        )
    ]
    assert len(rows) == 10
    result = totals(rows, currency="GBP")
    # 4095 grocer + 1800 card's own GBP + 4500 + 405 + 405 + 450 fee.
    assert result.spend == 11655
    # 2500.00 * 0.9 = 225000, and 0.35 * 0.9 = 0.315 rounds half-even to 0.32.
    assert result.income == 225032
    assert result.unconverted == 0
    # The repayment leaves one account and arrives in the other, so it nets to nothing.
    assert result.moved[DEBT_REPAYMENT] == 0
