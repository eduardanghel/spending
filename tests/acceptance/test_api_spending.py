"""Spending by merchant and by country on the deployed API.

The rows are synthetic and booked in a month long before any real data, so they can't move
this month's figures that other acceptance tests check, and nothing else lands in that month.
"""

import datetime as dt
import uuid
from typing import Any

import pytest
from django.db.backends.base.base import BaseDatabaseWrapper

from spending.money import minor_exponent
from tests.acceptance.conftest import Fetch

MONTH = dt.date(2001, 3, 1)


def _expected(by: str) -> dict[str, Any]:
    from django.utils import timezone

    from ledger.selectors import spend_breakdown

    b = spend_breakdown(MONTH, by=by, today=timezone.localdate())
    return {
        "month": f"{MONTH:%Y-%m}",
        "by": by,
        "currency": b.currency,
        "total": {
            "amount": b.total,
            "currency": b.currency,
            "exponent": minor_exponent(b.currency),
        },
        "unconverted": b.unconverted,
        "groups": [
            {
                "key": g.key,
                "name": g.name,
                "spend": {
                    "amount": g.spend,
                    "currency": g.currency,
                    "exponent": minor_exponent(g.currency),
                },
                "count": g.count,
            }
            for g in b.groups
        ],
    }


@pytest.fixture
def synthetic_month(db_connection: BaseDatabaseWrapper) -> Any:
    from django.conf import settings

    from connections.models import Account, Connection, Institution
    from ledger.models import Transaction

    token = uuid.uuid4().hex[:12]
    currency = settings.REPORTING_CURRENCY
    institution = Institution.objects.create(
        name=f"Acceptance Spending {token}", country="", connector_type="file"
    )
    try:
        connection = Connection.objects.create(
            institution=institution, status=Connection.Status.ACTIVE
        )
        account = Account.objects.create(
            connection=connection,
            external_id=f"acceptance-spending-{token}",
            name="Synthetic current",
            type=Account.Type.CURRENT,
            currency=currency,
        )
        # (merchant, country, amount, kind): two spellings of one shop, a refund, a
        # blank-country row, and a transfer that must stay out. Rows are 3 days apart, so
        # no two foreign days are consecutive and trip detection can't open a trip on them.
        rows = [
            (f"Acceptance Shop {token}", "JP", -1200, "spend"),
            (f"ACCEPTANCE  SHOP {token}", "JP", -800, "spend"),
            (f"Acceptance Shop {token}", "JP", 300, "refund"),
            (f"Acceptance Cafe {token}", "", -450, "spend"),
            (f"Acceptance Move {token}", "FR", -9999, "transfer"),
        ]
        for n, (merchant, country, amount, kind) in enumerate(rows):
            Transaction.objects.create(
                account=account,
                dedupe_hash=f"acceptance-spending-{token}-{n}",
                booked_on=MONTH + dt.timedelta(days=3 * n),
                amount=amount,
                currency=currency,
                amount_reporting=amount,
                reporting_currency=currency,
                flow_kind=kind,
                status="booked",
                merchant=merchant,
                country=country,
            )
        yield token
    finally:
        Transaction.objects.filter(account__connection__institution=institution).delete()
        Account.objects.filter(connection__institution=institution).delete()
        Connection.objects.filter(institution=institution).delete()
        institution.delete()


def test_spending_by_merchant_on_staging(
    fetch: Fetch,
    api_token: str,
    synthetic_month: str,
) -> None:
    resp = fetch(
        f"/api/v1/spending?month={MONTH:%Y-%m}&by=merchant",
        headers={"Authorization": f"Bearer {api_token}"},
    )
    assert resp.status == 200, f"/spending by merchant got {resp.status}"
    assert resp.body == _expected("merchant"), "the API differs from the selector"
    got = {g["key"]: (g["spend"]["amount"], g["count"]) for g in resp.body["groups"]}
    token = synthetic_month
    # Both spellings fold into one shop, and its refund nets inside it.
    assert got[f"acceptance shop {token}"] == (1700, 3), got
    assert got[f"acceptance cafe {token}"] == (450, 1), got
    assert f"acceptance move {token}" not in got, "a transfer was counted as spend"
    assert sum(a for a, _ in got.values()) == resp.body["total"]["amount"]


def test_spending_by_country_on_staging(
    fetch: Fetch,
    api_token: str,
    synthetic_month: str,
) -> None:
    resp = fetch(
        f"/api/v1/spending?month={MONTH:%Y-%m}&by=country",
        headers={"Authorization": f"Bearer {api_token}"},
    )
    assert resp.status == 200, f"/spending by country got {resp.status}"
    assert resp.body == _expected("country"), "the API differs from the selector"
    groups = {g["key"]: g for g in resp.body["groups"]}
    assert groups["JP"]["name"] == "Japan"
    assert groups["JP"]["spend"]["amount"] >= 1700
    assert "" in groups, "the blank-country row lost its group"
    assert sum(g["spend"]["amount"] for g in groups.values()) == resp.body["total"]["amount"]


def test_spending_needs_a_token_on_staging(fetch: Fetch) -> None:
    resp = fetch("/api/v1/spending")
    assert resp.status == 401, f"/spending without a token got {resp.status}, expected 401"


def test_spending_refuses_an_unknown_dimension_on_staging(
    fetch: Fetch,
    api_token: str,
) -> None:
    resp = fetch("/api/v1/spending?by=category", headers={"Authorization": f"Bearer {api_token}"})
    assert resp.status == 400, f"/spending?by=category got {resp.status}, expected 400"
