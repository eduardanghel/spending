import pytest
from django.test import Client, override_settings

from spending.settings import check_iap_audience, resolve_service_role
from spending.urls import build_urlpatterns


@override_settings(ROOT_URLCONF="tests.urlconfs.api")
def test_api_role_404s_admin(client: Client) -> None:
    assert client.get("/admin/").status_code == 404
    assert client.get("/admin/login/").status_code == 404


@override_settings(ROOT_URLCONF="tests.urlconfs.api")
@pytest.mark.django_db
def test_api_role_serves_health_and_ready(client: Client) -> None:
    assert client.get("/health").status_code == 200
    assert client.get("/ready").status_code == 200


@override_settings(ROOT_URLCONF="tests.urlconfs.admin")
def test_admin_role_serves_admin(client: Client) -> None:
    assert client.get("/admin/", follow=False).status_code == 302
    assert client.get("/admin/login/").status_code == 200


@override_settings(ROOT_URLCONF="tests.urlconfs.job")
def test_job_role_has_no_routes(client: Client) -> None:
    assert build_urlpatterns("job") == []
    assert client.get("/health").status_code == 404


def test_bad_role_rejected() -> None:
    with pytest.raises(RuntimeError):
        resolve_service_role({"SERVICE_ROLE": "superuser"})


@pytest.mark.parametrize(
    ("env", "role"),
    [
        ({}, "admin"),
        ({"ENVIRONMENT": "ci"}, "admin"),
        ({"ENVIRONMENT": "staging"}, "api"),
        ({"ENVIRONMENT": "prod"}, "api"),
        ({"ENVIRONMENT": "prod", "SERVICE_ROLE": "job"}, "job"),
    ],
)
def test_default_role_depends_on_environment(env: dict[str, str], role: str) -> None:
    assert resolve_service_role(env) == role


@pytest.mark.parametrize("environment", ["staging", "prod"])
def test_admin_without_audience_refused_in_staging(environment: str) -> None:
    with pytest.raises(RuntimeError):
        check_iap_audience({"ENVIRONMENT": environment, "SERVICE_ROLE": "admin"})


def test_audience_rules_otherwise_allow() -> None:
    check_iap_audience({"ENVIRONMENT": "staging", "SERVICE_ROLE": "admin", "IAP_AUDIENCE": "x"})
    check_iap_audience({"ENVIRONMENT": "staging", "SERVICE_ROLE": "api"})
    check_iap_audience({"ENVIRONMENT": "local", "SERVICE_ROLE": "admin"})
