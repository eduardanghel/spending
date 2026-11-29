import datetime as dt
from decimal import Decimal

import pytest

from connections.models import Account, BalanceSnapshot, Connection, Institution
from insights.domain import debt
from insights.domain.debt import Terms
from insights.models import DebtTerms
from tests.api.conftest import CheckedClient

pytestmark = [pytest.mark.django_db, pytest.mark.urls("tests.urlconfs.api")]

TODAY = dt.date(2026, 11, 29)  # a Sunday


@pytest.fixture(autouse=True)
def _today(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("insights.api.views.timezone.localdate", lambda: TODAY)


def _account(name: str, type_: str, country: str = "GB") -> Account:
    inst = Institution.objects.create(name=f"{name} Bank", country=country, connector_type="file")
    conn = Connection.objects.create(institution=inst, status="active")
    return Account.objects.create(
        connection=conn, external_id=name, name=name, type=type_, currency="GBP"
    )


def _snap(account: Account, as_of: dt.date, amount: int) -> None:
    BalanceSnapshot.objects.create(
        account=account,
        as_of=as_of,
        amount=amount,
        currency="GBP",
        amount_reporting=amount,
        reporting_currency="GBP",
    )


def test_net_worth_range_and_thinning(api_client: CheckedClient) -> None:
    current = _account("Cur", "current")
    card = _account("Card", "card", "US")
    _snap(current, TODAY - dt.timedelta(days=800), 100000)
    _snap(card, TODAY - dt.timedelta(days=800), -20000)
    _snap(current, TODAY - dt.timedelta(days=2), 150000)

    month = api_client.get("/api/v1/net-worth").json()
    assert month["currency"] == "GBP"
    assert len(month["series"]) == 31
    assert month["series"][0] == {
        "day": "2026-10-30",
        "total": {"amount": 80000, "currency": "GBP"},
        "unconverted": 0,
    }
    assert month["series"][-1]["total"] == {"amount": 130000, "currency": "GBP"}
    assert month["latest"] == {
        "day": "2026-11-29",
        "by_group": {
            "cash": {"amount": 150000, "currency": "GBP"},
            "cards": {"amount": -20000, "currency": "GBP"},
        },
        "by_country": {
            "GB": {"amount": 150000, "currency": "GBP"},
            "US": {"amount": -20000, "currency": "GBP"},
        },
        "unconverted": 0,
    }

    assert len(api_client.get("/api/v1/net-worth?range=3m").json()["series"]) == 92
    year = api_client.get("/api/v1/net-worth?range=1y").json()
    assert len(year["series"]) == 366  # not thinned: spans 365 days

    everything = api_client.get("/api/v1/net-worth?range=all").json()["series"]
    days = [dt.date.fromisoformat(p["day"]) for p in everything]
    assert days[0] > TODAY - dt.timedelta(days=801)
    assert all(d.weekday() == 6 for d in days[:-1])
    assert days[-1] == TODAY
    assert len(everything) < 130


def test_net_worth_point_counts_unconverted_snapshots(api_client: CheckedClient) -> None:
    current = _account("Cur", "current")
    _snap(current, TODAY - dt.timedelta(days=5), 100000)
    BalanceSnapshot.objects.create(
        account=_account("Abroad", "current", "US"),
        as_of=TODAY - dt.timedelta(days=2),
        amount=5000,
        currency="USD",
    )

    series = {p["day"]: p for p in api_client.get("/api/v1/net-worth").json()["series"]}
    assert series["2026-11-26"]["unconverted"] == 0
    assert series["2026-11-27"]["unconverted"] == 1
    assert series["2026-11-27"]["total"]["amount"] == 100000  # left out, not counted as 0


def test_net_worth_all_without_snapshots(api_client: CheckedClient) -> None:
    body = api_client.get("/api/v1/net-worth?range=all").json()
    assert body == {"currency": "GBP", "series": [], "latest": None}


@pytest.mark.parametrize("bad", ["2y", "", "ALL", "1m,3m"])
def test_bad_range_400(api_client: CheckedClient, bad: str) -> None:
    assert api_client.get("/api/v1/net-worth", {"range": bad}).status_code == 400


def test_debts_payload(api_client: CheckedClient) -> None:
    card = _account("Card", "card")
    for as_of, amount in [
        (dt.date(2026, 7, 31), -300000),
        (dt.date(2026, 8, 31), -270000),
        (dt.date(2026, 9, 30), -240000),
        (dt.date(2026, 10, 31), -210000),
    ]:
        _snap(card, as_of, amount)
    DebtTerms.objects.create(
        account=card,
        currency="GBP",
        apr=Decimal("24.900"),
        promo_apr=Decimal("0.000"),
        promo_ends_on=dt.date(2026, 12, 15),
        min_payment=5000,
    )
    bare = _account("Bare", "loan")
    _snap(bare, dt.date(2026, 10, 31), -50000)

    body = api_client.get("/api/v1/debts").json()
    assert [d["name"] for d in body] == ["Bare", "Card"]
    bare_line, card_line = body
    assert bare_line["terms"] is None
    assert bare_line["projection"] is None
    assert bare_line["promo_warning"] is False
    assert bare_line["owed"] == {"amount": 50000, "currency": "GBP"}

    assert card_line["account_id"] == card.id
    assert card_line["owed"] == {"amount": 210000, "currency": "GBP"}
    assert card_line["terms"] == {
        "apr": "24.900",
        "promo_apr": "0.000",
        "promo_ends_on": "2026-12-15",
        "min_payment": {"amount": 5000, "currency": "GBP"},
    }
    assert card_line["monthly_payment"] == {"amount": 30000, "currency": "GBP"}
    assert card_line["promo_warning"] is True
    projection = card_line["projection"]
    expected = debt.project(
        210000,
        Terms(Decimal("24.900"), Decimal("0.000"), dt.date(2026, 12, 15), 5000),
        30000,
        today=TODAY,
    )
    assert projection == {
        "payoff_on": expected.payoff_on.isoformat() if expected.payoff_on else None,
        "months": expected.months,
        "balance_at_promo_end": {"amount": expected.balance_at_promo_end, "currency": "GBP"},
        "total_interest": {"amount": expected.total_interest, "currency": "GBP"},
    }
    assert expected.months == 8
