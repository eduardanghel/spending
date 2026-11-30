import datetime as dt
from pathlib import Path
from typing import Any

import pytest

from connections.models import Account, Connection, Institution
from ledger.models import Transaction
from ledger.selectors import spend_breakdown
from tests.api.conftest import CheckedClient

pytestmark = [pytest.mark.django_db, pytest.mark.urls("tests.urlconfs.api")]

TODAY = dt.date(2026, 11, 20)
MONTH = dt.date(2026, 11, 1)
_n = 0


@pytest.fixture(autouse=True)
def _today(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("insights.api.views.timezone.localdate", lambda: TODAY)


@pytest.fixture
def account() -> Account:
    inst = Institution.objects.create(name="Bank", country="GB", connector_type="file")
    conn = Connection.objects.create(institution=inst, status="active")
    return Account.objects.create(
        connection=conn, external_id="a", name="Main", type="current", currency="GBP"
    )


def _txn(account: Account, amount: int, merchant: str = "", **kw: Any) -> None:
    global _n
    _n += 1
    Transaction.objects.create(
        account=account,
        dedupe_hash=f"sp{_n}",
        booked_on=kw.pop("on", dt.date(2026, 11, 5)),
        amount=amount,
        currency="GBP",
        amount_reporting=(reporting := kw.pop("reporting", amount)),
        reporting_currency="GBP" if reporting is not None else "",
        flow_kind=kw.pop("kind", "spend"),
        status="booked",
        merchant=merchant,
        **kw,
    )


def _money(amount: int) -> dict[str, Any]:
    return {"amount": amount, "currency": "GBP"}


def test_merchants_fold_case_and_spaces(account: Account) -> None:
    _txn(account, -500, "Corner  Shop")
    _txn(account, -700, "CORNER SHOP")
    _txn(account, -300, "corner shop")
    _txn(account, -300, "Corner  Shop")
    _txn(account, -100, "")

    b = spend_breakdown(MONTH, by="merchant", today=TODAY)

    assert [(g.key, g.name, g.spend, g.count) for g in b.groups] == [
        ("corner shop", "Corner  Shop", 1800, 4),
        ("", "", 100, 1),
    ]
    assert b.total == 1900


def test_countries_are_named_and_blank_kept(account: Account) -> None:
    _txn(account, -500, "A", country="JP")
    _txn(account, -200, "B", country="")
    _txn(account, -900, "C", country="FR")

    b = spend_breakdown(MONTH, by="country", today=TODAY)

    assert [(g.key, g.name, g.spend) for g in b.groups] == [
        ("FR", "France", 900),
        ("JP", "Japan", 500),
        ("", "", 200),
    ]


def test_window_is_month_to_date_and_matches_the_summary(account: Account) -> None:
    from insights.selectors import month_summary

    _txn(account, -100, "In", on=dt.date(2026, 11, 1))
    _txn(account, -200, "In", on=TODAY)
    _txn(account, -400, "Later", on=dt.date(2026, 11, 21))
    _txn(account, -800, "Before", on=dt.date(2026, 10, 31))
    _txn(account, -50, "Moved", kind="transfer")
    _txn(account, -60, "Late", reporting=None)
    _txn(account, 30, "In", kind="refund")

    b = spend_breakdown(MONTH, by="merchant", today=TODAY)

    assert [(g.key, g.spend) for g in b.groups] == [("in", 270)]
    assert b.total == month_summary(MONTH, today=TODAY).totals.spend == 270
    assert b.unconverted == 1


def test_unknown_dimension_is_refused() -> None:
    with pytest.raises(ValueError, match="by"):
        spend_breakdown(MONTH, by="category", today=TODAY)


def test_endpoint_equals_selector(account: Account, api_client: CheckedClient) -> None:
    _txn(account, -500, "Shop", country="GB")
    _txn(account, -250, "Cafe", country="FR")

    body = api_client.get("/api/v1/spending", {"month": "2026-11", "by": "country"}).json()

    b = spend_breakdown(MONTH, by="country", today=TODAY)
    assert body == {
        "month": "2026-11",
        "by": "country",
        "currency": "GBP",
        "total": _money(b.total),
        "unconverted": 0,
        "groups": [
            {"key": g.key, "name": g.name, "spend": _money(g.spend), "count": g.count}
            for g in b.groups
        ],
    }
    assert [g["key"] for g in body["groups"]] == ["GB", "FR"]


def test_endpoint_defaults_to_merchants_this_month(
    account: Account, api_client: CheckedClient
) -> None:
    _txn(account, -500, "Shop")
    body = api_client.get("/api/v1/spending").json()
    assert (body["month"], body["by"]) == ("2026-11", "merchant")
    assert body["groups"] == [{"key": "shop", "name": "Shop", "spend": _money(500), "count": 1}]


@pytest.mark.parametrize(
    "params", [{"by": "category"}, {"by": ""}, {"month": "2026-13"}, {"month": "nov"}]
)
def test_endpoint_refuses_bad_params(api_client: CheckedClient, params: dict[str, str]) -> None:
    assert api_client.get("/api/v1/spending", params).status_code == 400


def test_endpoint_needs_a_token(anon_client: CheckedClient) -> None:
    assert anon_client.get("/api/v1/spending").status_code == 401


def test_by_choices_follow_the_selector_breakdowns() -> None:
    import yaml
    from rest_framework.serializers import ChoiceField

    from insights.api.serializers import SpendingSerializer
    from ledger.selectors import BREAKDOWNS

    by = SpendingSerializer().fields["by"]
    assert isinstance(by, ChoiceField)
    assert list(by.choices) == list(BREAKDOWNS)
    doc = yaml.safe_load((Path(__file__).parents[2] / "openapi.yaml").read_text())
    ref = doc["components"]["schemas"]["Spending"]["properties"]["by"]["$ref"]
    assert doc["components"]["schemas"][ref.rsplit("/", 1)[1]]["enum"] == list(BREAKDOWNS)
