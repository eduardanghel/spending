"""The debt view reads card balances and promo terms, checked on the deployed stack."""

import datetime as dt

import pytest
from django.db.backends.base.base import BaseDatabaseWrapper

from spending.money import minor_exponent
from tests.acceptance.api_helpers import read, retry
from tests.acceptance.conftest import Fetch
from tests.acceptance.insights_data import (
    add_debt_terms,
    ensure_current_rate,
    foreign_currency,
    in_reporting,
    synthetic_account,
)


def test_debt_view_on_staging(db_connection: BaseDatabaseWrapper) -> None:
    from django.conf import settings
    from django.utils import timezone

    from insights.domain.debt import month_ends
    from insights.selectors import debts
    from insights.stages import PromoWarningsTask
    from ledger.pipeline import StageContext
    from ledger.services.snapshots import write_snapshot
    from notify.models import Notification

    currency = settings.REPORTING_CURRENCY
    today = timezone.localdate()
    promo_ends_on = today + dt.timedelta(days=30)
    with synthetic_account("Debts", kind="card", connector_type="file") as card:
        dedupe_key = f"promo:{card.id}:{promo_ends_on.isoformat()}"
        try:
            ends = month_ends(today)
            # ends[0] predates the first snapshot, so it is skipped: 600000 fell over 2 months.
            write_snapshot(card, ends[1], -300000, currency)
            write_snapshot(card, ends[2], -270000, currency)
            write_snapshot(card, ends[3], -240000, currency)
            write_snapshot(card, today, -210000, currency)
            add_debt_terms(card, apr="24.900", promo_apr="0", promo_ends_on=promo_ends_on)

            lines = debts(today, account_ids=[card.id])
            assert len(lines) == 1, f"expected one debt line, got {len(lines)}"
            line = lines[0]
            assert line.owed == 210000, f"owed was {line.owed}"
            assert line.monthly_payment == 30000, f"monthly payment was {line.monthly_payment}"
            assert line.projection is not None, "no payoff projection"
            assert line.projection.payoff_on is not None, "the projection never pays off"
            assert line.promo_warning is True, "no promo warning 30 days before the promo ends"

            ctx = StageContext(connection_ids=(card.connection_id,))
            for attempt in (1, 2):
                result = PromoWarningsTask().run(ctx)
                assert result.ok, f"the {result.name} task failed on run {attempt}"
            sent = Notification.objects.filter(dedupe_key=dedupe_key)
            assert sent.count() == 1, f"expected one promo notification, got {sent.count()}"
            assert sent.get().type == Notification.Type.PROMO_ENDING, "wrong notification type"
        finally:
            Notification.objects.filter(dedupe_key=dedupe_key).delete()


@pytest.mark.usefixtures("sync_lock")
def test_foreign_debt_in_reporting_currency_on_staging(fetch: Fetch, api_token: str) -> None:
    from django.utils import timezone

    from insights.domain.debt import month_ends
    from ledger.services.snapshots import write_snapshot

    currency = foreign_currency()
    ensure_current_rate(currency)
    today = timezone.localdate()
    with synthetic_account(
        "Foreign Debt", kind="card", connector_type="file", currency=currency
    ) as card:
        ends = month_ends(today)
        for day, owed in ((ends[1], 300000), (ends[2], 270000), (ends[3], 240000), (today, 210000)):
            write_snapshot(card, day, -owed, currency)
        add_debt_terms(
            card,
            apr="24.900",
            promo_apr="0",
            promo_ends_on=today + dt.timedelta(days=90),
            min_payment=2501,
        )

        def check() -> None:
            body = read(fetch, api_token, "/api/v1/debts")
            line = next((d for d in body if d["account_id"] == card.id), None)
            assert line is not None, "the card is missing from /debts"
            assert line["owed"] == {
                "amount": 210000,
                "currency": currency,
                "exponent": minor_exponent(currency),
            }
            assert line["owed_reporting"] == in_reporting(210000, currency)
            assert line["monthly_payment_reporting"] == in_reporting(30000, currency)
            terms = line["terms"]
            assert terms["min_payment"] == {
                "amount": 2501,
                "currency": currency,
                "exponent": minor_exponent(currency),
            }
            assert terms["min_payment_reporting"] == in_reporting(2501, currency)
            projection = line["projection"]
            for name in ("balance_at_promo_end", "total_interest"):
                original = projection[name]
                assert original is not None and original["currency"] == currency, name
                assert projection[f"{name}_reporting"] == in_reporting(
                    original["amount"], currency
                ), name
            assert line["unconverted"] == 0

        retry(check)
