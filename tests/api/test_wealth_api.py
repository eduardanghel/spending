import datetime as dt
from decimal import Decimal

import pytest

from connections.models import Account
from insights.domain import debt
from insights.domain.debt import Terms
from tests.api.conftest import CheckedClient
from tests.factories import (
    AccountFactory,
    BalanceSnapshotFactory,
    DebtTermsFactory,
    FxRateFactory,
)

pytestmark = [pytest.mark.django_db, pytest.mark.urls("tests.urlconfs.api")]

TODAY = dt.date(2026, 11, 29)  # a Sunday


@pytest.fixture(autouse=True)
def _today(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("insights.api.views.timezone.localdate", lambda: TODAY)


def _account(name: str, type_: str, country: str = "GB", currency: str = "GBP") -> Account:
    return AccountFactory.create(
        connection__institution__name=f"{name} Bank",
        connection__institution__country=country,
        name=name,
        type=type_,
        currency=currency,
    )


def _snap(account: Account, as_of: dt.date, amount: int) -> None:
    BalanceSnapshotFactory.create(
        account=account,
        as_of=as_of,
        amount=amount,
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
        "total": {"amount": 80000, "currency": "GBP", "exponent": 2},
        "unconverted": 0,
    }
    assert month["series"][-1]["total"] == {"amount": 130000, "currency": "GBP", "exponent": 2}
    assert month["latest"] == {
        "day": "2026-11-29",
        "by_group": {
            "cash": {"amount": 150000, "currency": "GBP", "exponent": 2},
            "cards": {"amount": -20000, "currency": "GBP", "exponent": 2},
        },
        "by_country": {
            "GB": {"amount": 150000, "currency": "GBP", "exponent": 2},
            "US": {"amount": -20000, "currency": "GBP", "exponent": 2},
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
    # 801 days from a Friday to a Sunday: the 114 Sundays before today, then today.
    assert len(everything) == 115


def test_thinned_point_counts_unconverted_snapshots(api_client: CheckedClient) -> None:
    _snap(_account("Cur", "current"), TODAY - dt.timedelta(days=800), 100000)
    BalanceSnapshotFactory.create(
        account=_account("Abroad", "current", "US"),
        as_of=TODAY - dt.timedelta(days=400),
        amount=5000,
        currency="USD",
    )

    series = api_client.get("/api/v1/net-worth?range=all").json()["series"]
    assert len(series) == 115  # thinned to weekly points
    cutoff = (TODAY - dt.timedelta(days=400)).isoformat()
    before = [p for p in series if p["day"] < cutoff]
    after = [p for p in series if p["day"] >= cutoff]
    assert before and after
    assert {p["unconverted"] for p in before} == {0}
    assert {p["unconverted"] for p in after} == {1}
    assert {p["total"]["amount"] for p in series} == {100000}  # left out, not counted as 0


def test_net_worth_point_counts_unconverted_snapshots(api_client: CheckedClient) -> None:
    current = _account("Cur", "current")
    _snap(current, TODAY - dt.timedelta(days=5), 100000)
    BalanceSnapshotFactory.create(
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
    DebtTermsFactory.create(
        account=card,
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
    assert bare_line["owed"] == {"amount": 50000, "currency": "GBP", "exponent": 2}

    assert card_line["account_id"] == card.id
    assert card_line["owed"] == {"amount": 210000, "currency": "GBP", "exponent": 2}
    assert card_line["terms"] == {
        "apr": "24.900",
        "promo_apr": "0.000",
        "promo_ends_on": "2026-12-15",
        "min_payment": {"amount": 5000, "currency": "GBP", "exponent": 2},
        "min_payment_reporting": {"amount": 5000, "currency": "GBP", "exponent": 2},
    }
    assert card_line["owed_reporting"] == card_line["owed"]
    assert card_line["monthly_payment_reporting"] == card_line["monthly_payment"]
    assert card_line["unconverted"] == 0
    assert bare_line["owed_reporting"] == bare_line["owed"]
    assert bare_line["monthly_payment"] is None  # no history and no terms: nothing to show
    assert bare_line["monthly_payment_reporting"] is None
    assert card_line["monthly_payment"] == {"amount": 30000, "currency": "GBP", "exponent": 2}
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
        "balance_at_promo_end": {
            "amount": expected.balance_at_promo_end,
            "currency": "GBP",
            "exponent": 2,
        },
        "total_interest": {"amount": expected.total_interest, "currency": "GBP", "exponent": 2},
        "balance_at_promo_end_reporting": {
            "amount": expected.balance_at_promo_end,
            "currency": "GBP",
            "exponent": 2,
        },
        "total_interest_reporting": {
            "amount": expected.total_interest,
            "currency": "GBP",
            "exponent": 2,
        },
    }
    assert expected.months == 8


def test_debt_without_history_pays_the_minimum(api_client: CheckedClient) -> None:
    card = _account("Fresh", "card")
    _snap(card, dt.date(2026, 10, 31), -80000)  # one month end: no paydown to observe
    DebtTermsFactory.create(
        account=card,
        apr=Decimal("19.900"),
        min_payment=7500,
    )

    (line,) = api_client.get("/api/v1/debts").json()
    assert line["monthly_payment"] == {"amount": 7500, "currency": "GBP", "exponent": 2}
    assert line["monthly_payment_reporting"] == {"amount": 7500, "currency": "GBP", "exponent": 2}
    # Worked by hand: 19.9% a year is 1.6583% a month, each month's interest rounded half-even
    # before the 75.00 comes off. Month 1: 800.00 owed, 13.27 interest, 738.27 left; month 2:
    # 12.24 on that, 675.51 left; and so on until month 12 starts at 61.73, adds 1.02 and is
    # cleared. Interest across the 12 months: 13.27 + 12.24 + 11.20 + 10.14 + 9.07 + 7.98 +
    # 6.86 + 5.73 + 4.59 + 3.42 + 2.23 + 1.02 = 87.75.
    assert line["projection"] == {
        "payoff_on": "2027-11-29",
        "months": 12,
        "balance_at_promo_end": None,
        "total_interest": {"amount": 8775, "currency": "GBP", "exponent": 2},
        "balance_at_promo_end_reporting": None,
        "total_interest_reporting": {"amount": 8775, "currency": "GBP", "exponent": 2},
    }


def test_foreign_debt_payload_has_reporting_amounts(api_client: CheckedClient) -> None:
    from ledger.domain.fx import to_reporting

    FxRateFactory.create(date=dt.date(2026, 11, 27), rate=Decimal("0.85"))
    card = _account("Euro Card", "card", currency="EUR")
    for as_of, amount in [
        (dt.date(2026, 7, 31), -300000),
        (dt.date(2026, 8, 31), -270000),
        (dt.date(2026, 9, 30), -240000),
        (dt.date(2026, 10, 31), -210000),
    ]:
        BalanceSnapshotFactory.create(account=card, as_of=as_of, amount=amount, currency="EUR")
    DebtTermsFactory.create(
        account=card,
        apr=Decimal("24.900"),
        promo_apr=Decimal("0.000"),
        promo_ends_on=dt.date(2026, 12, 15),
        min_payment=5001,
    )

    [line] = api_client.get("/api/v1/debts").json()

    def gbp(amount: int) -> dict[str, object]:
        return {"amount": amount, "currency": "GBP", "exponent": 2}

    assert line["owed"] == {"amount": 210000, "currency": "EUR", "exponent": 2}
    assert line["owed_reporting"] == gbp(178500)
    assert line["monthly_payment_reporting"] == gbp(25500)
    # 50.01 EUR at 0.85 is 4250.85 pence: rounded once, half-even, to 4251.
    assert line["terms"]["min_payment"] == {"amount": 5001, "currency": "EUR", "exponent": 2}
    assert line["terms"]["min_payment_reporting"] == gbp(4251)
    projection = line["projection"]
    rates = {"EUR": Decimal("0.85")}
    for name in ("balance_at_promo_end", "total_interest"):
        original = projection[name]
        assert original["currency"] == "EUR"
        want = to_reporting(original["amount"], "EUR", rates, "GBP")
        assert want is not None
        assert projection[f"{name}_reporting"] == gbp(want)
    assert line["unconverted"] == 0
