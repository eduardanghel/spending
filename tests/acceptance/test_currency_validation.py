"""The admin on staging refuses currency codes the API can't serve, and none are stored.

The API sends each amount's ISO exponent, which a code like XAU (no minor unit) or a typo
doesn't have, so a row holding one would make every list that shows it answer 500.
"""

import datetime as dt
import re
import uuid
from collections.abc import Iterator
from typing import TYPE_CHECKING

import pytest
from django.db.backends.base.base import BaseDatabaseWrapper

from tests.acceptance.admin_pages import admin_client
from tests.acceptance.insights_data import synthetic_account, synthetic_category

if TYPE_CHECKING:
    from django.test import Client
    from django.test.client import _MonkeyPatchedWSGIResponse as Response

# Every currency field the admin can edit, as (app label, model, field).
CURRENCY_FIELDS = [
    ("connections", "Account", "currency"),
    ("connections", "BalanceSnapshot", "currency"),
    ("connections", "BalanceSnapshot", "reporting_currency"),
    ("insights", "Budget", "currency"),
    ("insights", "Subscription", "currency"),
    ("insights", "ManualValuation", "currency"),
    ("insights", "DebtTerms", "currency"),
    ("ledger", "FxRate", "currency"),
    ("ledger", "FxRate", "quote_currency"),
    ("ledger", "Transaction", "currency"),
    ("ledger", "Transaction", "original_currency"),
    ("ledger", "Transaction", "reporting_currency"),
]

# Its own month, so no other acceptance test's budget clashes with it.
BUDGET_MONTH = dt.date(2001, 11, 1)


@pytest.fixture
def staff(db_connection: BaseDatabaseWrapper) -> Iterator["Client"]:
    with admin_client() as client:
        yield client


def _refused_on_currency(response: "Response") -> None:
    assert response.status_code == 200, f"the add form answered {response.status_code}"
    html = response.content.decode()
    # The admin gives each field's error list its own id, so this is the currency field's.
    errors = re.search(r'id="id_currency_error">(.*?)</ul>', html, re.S)
    assert errors, "no error next to the currency field"
    assert "is not an ISO 4217 currency with a minor unit" in errors.group(1), errors.group(1)


def test_account_add_form_refuses_xau_on_staging(staff: "Client") -> None:
    from connections.models import Account

    with synthetic_account("Currency") as existing:
        external_id = f"acceptance-{uuid.uuid4().hex}"
        form = {
            "connection": str(existing.connection_id),
            "external_id": external_id,
            "name": "Acceptance gold pot",
            "type": Account.Type.SAVINGS,
            "is_active": "on",
        }
        _refused_on_currency(
            staff.post("/admin/connections/account/add/", {**form, "currency": "XAU"})
        )
        assert not Account.objects.filter(external_id=external_id).exists()
        # The same form with a real currency saves, so XAU was the only thing wrong with it.
        saved = staff.post("/admin/connections/account/add/", {**form, "currency": "GBP"})
        assert saved.status_code == 302, f"the GBP add answered {saved.status_code}"
        # synthetic_account deletes every account on its connection, this one included.
        assert Account.objects.filter(external_id=external_id).exists()


def test_budget_add_form_refuses_xau_on_staging(staff: "Client") -> None:
    from insights.models import Budget

    with synthetic_category("Acceptance Currency") as category:
        form = {"category": str(category.id), "month": BUDGET_MONTH.isoformat(), "limit": "1000"}
        _refused_on_currency(staff.post("/admin/insights/budget/add/", {**form, "currency": "XAU"}))
        assert not Budget.objects.filter(category=category).exists()
        saved = staff.post("/admin/insights/budget/add/", {**form, "currency": "GBP"})
        assert saved.status_code == 302, f"the GBP add answered {saved.status_code}"
        # Deleting the category deletes its budget.
        assert Budget.objects.filter(category=category).exists()


def test_no_stored_currency_is_one_the_api_cannot_serve(
    db_connection: BaseDatabaseWrapper,
) -> None:
    """Read-only: rows saved before the validator existed could still hold such a code.

    Fixing one changes data, so that is left to Eddie; this only reports it.
    """
    from django.apps import apps

    from spending.money import currency_code

    bad: dict[str, list[str]] = {}
    for app_label, model_name, field in CURRENCY_FIELDS:
        model = apps.get_model(app_label, model_name)
        codes = model.objects.exclude(**{field: ""}).values_list(field, flat=True).distinct()
        for code in codes:
            try:
                currency_code(code)
            except (ValueError, TypeError):
                bad.setdefault(f"{model_name}.{field}", []).append(code)
    assert not bad, f"stored currency codes the API can't serve: {bad}"
