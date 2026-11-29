"""Admin guards that keep manual institutions and their valuations consistent."""

import datetime as dt

import pytest
from django.contrib import admin
from django.contrib.auth import get_user_model
from django.http import HttpRequest
from django.test import Client, RequestFactory

from connections.admin import AccountAdmin, InstitutionAdmin
from connections.models import Account, Connection, ConnectorType, Institution
from insights.models import ManualValuation

pytestmark = pytest.mark.django_db


def _request() -> HttpRequest:
    return RequestFactory().get("/")


def _institution(connector_type: str = ConnectorType.MANUAL) -> Institution:
    return Institution.objects.create(
        name="Synthetic Pension Co", country="GB", connector_type=connector_type
    )


def _account(institution: Institution) -> Account:
    connection = Connection.objects.create(institution=institution, status="active")
    return Account.objects.create(
        connection=connection, external_id="ext-1", name="Pot", type="pension", currency="GBP"
    )


def test_connector_type_is_editable_on_a_new_institution() -> None:
    model_admin = InstitutionAdmin(Institution, admin.site)
    assert "connector_type" not in model_admin.get_readonly_fields(_request(), None)


def test_connector_type_is_editable_on_an_institution_without_connections() -> None:
    model_admin = InstitutionAdmin(Institution, admin.site)
    assert "connector_type" not in model_admin.get_readonly_fields(_request(), _institution())


def test_connector_type_is_read_only_once_the_institution_has_a_connection() -> None:
    institution = _institution()
    Connection.objects.create(institution=institution, status="active")
    model_admin = InstitutionAdmin(Institution, admin.site)
    assert "connector_type" in model_admin.get_readonly_fields(_request(), institution)


def test_connector_type_change_is_ignored_through_the_admin_once_connected(client: Client) -> None:
    user = get_user_model().objects.create_superuser("staff", "staff@example.com", "pw")
    client.force_login(user)
    institution = _institution()
    Connection.objects.create(institution=institution, status="active")
    response = client.post(
        f"/admin/connections/institution/{institution.pk}/change/",
        {
            "name": institution.name,
            "connector_type": ConnectorType.BANKSYNC,
            "external_id": "",
            "country": "GB",
            "notes": "",
        },
    )
    assert response.status_code == 302
    institution.refresh_from_db()
    assert institution.connector_type == ConnectorType.MANUAL


def test_currency_is_editable_on_an_account_without_valuations() -> None:
    model_admin = AccountAdmin(Account, admin.site)
    account = _account(_institution())
    assert "currency" not in model_admin.get_readonly_fields(_request(), None)
    assert "currency" not in model_admin.get_readonly_fields(_request(), account)
    assert "provider_name" in model_admin.get_readonly_fields(_request(), account)


def test_currency_is_read_only_on_an_account_with_valuations() -> None:
    account = _account(_institution())
    ManualValuation.objects.create(
        account=account, as_of=dt.date(2026, 10, 31), amount=100, currency="GBP"
    )
    model_admin = AccountAdmin(Account, admin.site)
    fields = model_admin.get_readonly_fields(_request(), account)
    assert "currency" in fields
    assert "provider_name" in fields
