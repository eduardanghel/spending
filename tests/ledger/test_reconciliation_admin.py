from datetime import date
from itertools import count
from typing import Any

import pytest
from django.contrib.auth import get_user_model
from django.template import Context, Template
from django.test import Client, override_settings
from django.utils import timezone

from connections.models import Account, BalanceSnapshot, Connection, Institution
from ledger.models import Transaction
from ledger.templatetags.money import minor_to_major

pytestmark = pytest.mark.django_db

URL = "/admin/ledger/transaction/reconciliation/"
RANGE = {"from": "2010-03-01", "to": "2010-03-31"}
_seq = count()


@pytest.fixture
def staff(client: Client) -> Client:
    user = get_user_model().objects.create_superuser("staff", "staff@example.com", "pw")
    client.force_login(user)
    return client


def _account(currency: str, name: str) -> Account:
    n = next(_seq)
    institution = Institution.objects.create(
        name=f"Synthetic Bank {n:03d}", country="GB", connector_type="manual"
    )
    connection = Connection.objects.create(institution=institution, status="active")
    return Account.objects.create(
        connection=connection,
        external_id=f"acc-{n}",
        name=name,
        type="current",
        currency=currency,
    )


def _txn(account: Account, amount: int, **extra: Any) -> None:
    fields: dict[str, Any] = {
        "account": account,
        "dedupe_hash": f"h-{next(_seq)}",
        "booked_on": date(2010, 3, 5),
        "amount": amount,
        "currency": account.currency,
        "amount_reporting": amount,
        "reporting_currency": "GBP",
        "flow_kind": "spend" if amount < 0 else "income",
        "status": "booked",
    }
    fields.update(extra)
    Transaction.objects.create(**fields)


@pytest.mark.parametrize(
    ("minor", "currency", "expected"),
    [
        (1500, "JPY", "1,500"),
        (30238, "GBP", "302.38"),
        (1234, "KWD", "1.234"),
        (-50, "GBP", "-0.50"),
        (-1234567, "GBP", "-12,345.67"),
        (0, "GBP", "0.00"),
        (5, "KWD", "0.005"),
        (None, "GBP", "—"),
    ],
)
def test_minor_to_major_filter(minor: int | None, currency: str, expected: str) -> None:
    assert minor_to_major(minor, currency) == expected


def test_filter_works_in_a_template() -> None:
    out = Template("{% load money %}{{ v|minor_to_major:c }}").render(
        Context({"v": 30238, "c": "GBP"})
    )
    assert out == "302.38"


def test_staff_sees_report(staff: Client) -> None:
    acc = _account("GBP", "Everyday")
    _txn(acc, -30238)
    _txn(acc, 100000)
    response = staff.get(URL, RANGE)
    assert response.status_code == 200
    body = response.content.decode()
    assert "Everyday" in body
    assert "Synthetic Bank" in body
    assert "302.38" in body
    assert "1,000.00" in body
    assert "GBP" in body


def test_defaults_to_previous_month(staff: Client) -> None:
    response = staff.get(URL)
    assert response.status_code == 200
    first = timezone.localdate().replace(day=1)
    last_month_end = first.fromordinal(first.toordinal() - 1)
    assert last_month_end.isoformat() in response.content.decode()


@pytest.mark.parametrize(
    "params",
    [
        {"from": "nonsense", "to": "2010-03-31"},
        {"from": "2010-03-01", "to": "2010-13-45"},
        {"from": "2010-04-01", "to": "2010-03-01"},
    ],
)
def test_bad_dates_show_error(staff: Client, params: dict[str, str]) -> None:
    response = staff.get(URL, params)
    assert response.status_code == 200
    assert "errorlist" in response.content.decode()


@override_settings(ROOT_URLCONF="tests.urlconfs.api")
def test_api_role_404s(client: Client) -> None:
    assert client.get(URL, RANGE).status_code == 404


def test_amounts_render_without_float(staff: Client) -> None:
    jpy = _account("JPY", "Yen wallet")
    kwd = _account("KWD", "Dinar wallet")
    gbp = _account("GBP", "Pound wallet")
    _txn(jpy, -1500, amount_reporting=None, reporting_currency="")
    _txn(kwd, -1234, amount_reporting=None, reporting_currency="")
    _txn(gbp, -30238)
    BalanceSnapshot.objects.create(
        account=kwd, as_of=date(2010, 3, 1), amount=12345, currency="KWD"
    )
    body = staff.get(URL, RANGE).content.decode()
    assert "-1,500" in body  # JPY native net, no decimals
    assert "-1.234" in body  # KWD native net, three decimals
    assert "-302.38" in body  # GBP native net
    assert "12.345" in body  # KWD opening snapshot


def test_totals_labelled_with_reporting_currency(staff: Client) -> None:
    _txn(_account("GBP", "Everyday"), -1000)
    body = staff.get(URL, RANGE).content.decode()
    assert "GBP" in body
    assert "£" not in body
    with override_settings(REPORTING_CURRENCY="EUR"):
        body = staff.get(URL, RANGE).content.decode()
    assert "EUR" in body
    assert "£" not in body


def test_changelist_links_to_report(staff: Client) -> None:
    body = staff.get("/admin/ledger/transaction/").content.decode()
    assert URL in body
