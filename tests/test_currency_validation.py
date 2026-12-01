"""Every currency field Eddie can type in the admin refuses codes the API can't serve.

The API sends each amount's ISO exponent, and `minor_exponent` raises for a code that
isn't an ISO 4217 currency with a minor unit. Without these checks such a code saves,
and every list showing the row answers 500.
"""

from collections.abc import Callable

import pytest
from django.contrib import admin
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db.models import Model
from django.test import Client, RequestFactory

from connections.models import Account, BalanceSnapshot
from insights.models import Budget, DebtTerms, ManualValuation, Subscription
from ledger.models import FxRate, Transaction
from spending.validators import validate_currency_code
from tests.acceptance.currency_fields import currency_fields
from tests.factories import (
    AccountFactory,
    BalanceSnapshotFactory,
    BudgetFactory,
    ConnectionFactory,
    DebtTermsFactory,
    FxRateFactory,
    InstitutionFactory,
    ManualValuationFactory,
    SubscriptionFactory,
    TransactionFactory,
)

pytestmark = pytest.mark.django_db

REFUSED = ["XAU", "ABC", "gbp"]
ACCEPTED = ["GBP", "JPY", "KWD"]


def _manual_valuation() -> ManualValuation:
    institution = InstitutionFactory.create(connector_type="manual")
    return ManualValuationFactory.create(account__connection__institution=institution)


# (model, field, a saved row). ManualValuation and DebtTerms must match their account's
# currency, so the tests move the account to the code under test first.
FIELDS: list[tuple[type[Model], str, Callable[[], Model]]] = [
    (Account, "currency", AccountFactory.create),
    (BalanceSnapshot, "currency", BalanceSnapshotFactory.create),
    (BalanceSnapshot, "reporting_currency", BalanceSnapshotFactory.create),
    (Budget, "currency", BudgetFactory.create),
    (Subscription, "currency", SubscriptionFactory.create),
    (ManualValuation, "currency", _manual_valuation),
    (DebtTerms, "currency", DebtTermsFactory.create),
    (FxRate, "currency", lambda: FxRateFactory.create(currency="USD", quote_currency="EUR")),
    (FxRate, "quote_currency", lambda: FxRateFactory.create(currency="USD", quote_currency="EUR")),
    (Transaction, "currency", TransactionFactory.create),
    (Transaction, "original_currency", TransactionFactory.create),
    (Transaction, "reporting_currency", TransactionFactory.create),
]
IDS = [f"{model.__name__}.{field}" for model, field, _ in FIELDS]


def test_fields_lists_every_currency_validated_field() -> None:
    """A new currency field left out of FIELDS would go untested, so this names it."""
    listed = {(model._meta.app_label, model.__name__, field) for model, field, _ in FIELDS}
    assert listed == set(currency_fields())


def _codes(error: ValidationError, field: str) -> list[str | None]:
    return [e.code for e in error.error_dict.get(field, [])]


def _full_clean_codes(row: Model, field: str, code: str) -> list[str | None]:
    setattr(row, field, code)
    account = getattr(row, "account", None)
    if isinstance(row, (ManualValuation, DebtTerms)) and account is not None:
        account.currency = code
    try:
        row.full_clean()
    except ValidationError as error:
        return _codes(error, field)
    return []


@pytest.mark.parametrize("code", REFUSED)
def test_validator_refuses_codes_the_api_cannot_serve(code: str) -> None:
    with pytest.raises(ValidationError) as caught:
        validate_currency_code(code)
    assert caught.value.code == "currency"
    assert code in caught.value.messages[0]


@pytest.mark.parametrize("code", ACCEPTED)
def test_validator_accepts_iso_codes_with_a_minor_unit(code: str) -> None:
    validate_currency_code(code)


def test_validator_refuses_a_non_string() -> None:
    with pytest.raises(ValidationError) as caught:
        validate_currency_code(826)
    assert caught.value.code == "currency"


@pytest.mark.parametrize(("model", "field", "make"), FIELDS, ids=IDS)
@pytest.mark.parametrize("code", REFUSED)
def test_full_clean_refuses(
    model: type[Model], field: str, make: Callable[[], Model], code: str
) -> None:
    assert "currency" in _full_clean_codes(make(), field, code)


@pytest.mark.parametrize(("model", "field", "make"), FIELDS, ids=IDS)
@pytest.mark.parametrize("code", ACCEPTED)
def test_full_clean_accepts(
    model: type[Model], field: str, make: Callable[[], Model], code: str
) -> None:
    assert _full_clean_codes(make(), field, code) == []


@pytest.mark.parametrize(
    ("model", "field"),
    [(Transaction, "original_currency"), (Transaction, "reporting_currency")],
)
def test_optional_currency_fields_still_take_blank(model: type[Model], field: str) -> None:
    row = TransactionFactory.create()
    assert _full_clean_codes(row, field, "") == []


def _admin_form_codes(model: type[Model], field: str, code: str) -> list[str | None]:
    """Errors the admin's add form gives `field` when it's typed as `code`."""
    request = RequestFactory().get("/")
    request.user = get_user_model().objects.create_superuser("staff", "s@example.com", "pw")
    form_class = admin.site._registry[model].get_form(request, None)
    form = form_class(data={field: code})
    assert field in form.fields, f"{model.__name__}.{field} isn't on its admin add form"
    form.is_valid()
    return [e.code for e in form.errors.as_data().get(field, [])]


@pytest.mark.parametrize(("model", "field", "make"), FIELDS, ids=IDS)
@pytest.mark.parametrize("code", REFUSED)
def test_admin_add_form_refuses(
    model: type[Model], field: str, make: Callable[[], Model], code: str
) -> None:
    assert "currency" in _admin_form_codes(model, field, code)


@pytest.mark.parametrize(("model", "field", "make"), FIELDS, ids=IDS)
@pytest.mark.parametrize("code", ACCEPTED)
def test_admin_add_form_accepts(
    model: type[Model], field: str, make: Callable[[], Model], code: str
) -> None:
    assert "currency" not in _admin_form_codes(model, field, code)


def test_admin_add_post_shows_the_error_and_saves_nothing(client: Client) -> None:
    client.force_login(get_user_model().objects.create_superuser("staff", "s@example.com", "pw"))
    connection = ConnectionFactory.create()
    response = client.post(
        "/admin/connections/account/add/",
        {
            "connection": connection.pk,
            "external_id": "ext-gold",
            "name": "Gold pot",
            "type": Account.Type.SAVINGS,
            "currency": "XAU",
            "is_active": "on",
        },
    )
    assert response.status_code == 200
    errors = response.context["adminform"].form.errors
    assert "ISO 4217" in errors["currency"][0]
    assert not Account.objects.filter(external_id="ext-gold").exists()
