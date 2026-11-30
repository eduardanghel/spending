"""The deployed api and admin answer only on their own hosts, and /health answers on any."""

import importlib.util
import json
import logging
from collections.abc import Iterator
from types import ModuleType
from unittest.mock import patch

import pytest
from django.test import Client, override_settings

import spending.settings
from spending.logging import JsonFormatter
from spending.settings import resolve_allowed_hosts, resolve_api_base_url
from tests.test_iap import AUD, CERTS, EMAIL, hdr, make_token

API = "api-123.europe-west2.run.app"


@pytest.mark.parametrize("environment", ["staging", "prod"])
@pytest.mark.parametrize("role", ["api", "admin"])
@pytest.mark.parametrize("raw", [None, "", " , ", "*", f"{API},*"])
def test_a_deployed_service_without_pinned_hosts_refuses_to_start(
    environment: str, role: str, raw: str | None
) -> None:
    env = {"ENVIRONMENT": environment, "SERVICE_ROLE": role, "IAP_AUDIENCE": "x"}
    if raw is not None:
        env["ALLOWED_HOSTS"] = raw
    with pytest.raises(RuntimeError, match="ALLOWED_HOSTS"):
        resolve_allowed_hosts(env)


def test_a_deployed_api_takes_its_hosts_from_the_environment() -> None:
    env = {"ENVIRONMENT": "prod", "SERVICE_ROLE": "api", "ALLOWED_HOSTS": f" {API} ,b.example,"}
    assert resolve_allowed_hosts(env) == [API, "b.example"]


@pytest.mark.parametrize(
    "env",
    [
        {},
        {"ENVIRONMENT": "ci", "SERVICE_ROLE": "api"},
        {"ENVIRONMENT": "staging", "SERVICE_ROLE": "job"},
        {"ENVIRONMENT": "local", "SERVICE_ROLE": "admin"},
    ],
)
def test_everything_else_defaults_to_any_host(env: dict[str, str]) -> None:
    # Local runs, tests and jobs, which take no HTTP traffic.
    assert resolve_allowed_hosts(env) == ["*"]


def load_settings(monkeypatch: pytest.MonkeyPatch, env: dict[str, str]) -> ModuleType:
    """Run spending/settings.py afresh under env, as a deployed process would at startup.

    It loads into a module of its own, so the settings every other test sees are untouched.
    """
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    spec = importlib.util.spec_from_file_location("settings_probe", spending.settings.__file__)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


DEPLOYED_API = {
    "ENVIRONMENT": "staging",
    "SERVICE_ROLE": "api",
    "DJANGO_SECRET_KEY": "test-only",
    "API_BASE_URL": f"https://{API}",
}


def test_deployed_settings_pin_the_hosts_the_resolver_gives(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The resolver tests above prove nothing if settings stops calling it.
    env = {**DEPLOYED_API, "ALLOWED_HOSTS": f"{API},b.example"}
    settings = load_settings(monkeypatch, env)
    assert settings.ALLOWED_HOSTS == resolve_allowed_hosts(env) == [API, "b.example"]


def test_deployed_settings_refuse_to_start_without_hosts(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ALLOWED_HOSTS", raising=False)
    with pytest.raises(RuntimeError, match="ALLOWED_HOSTS"):
        load_settings(monkeypatch, DEPLOYED_API)


ADMIN_HOSTS = ["admin-123.europe-west2.run.app", "admin-abc123-nw.a.run.app"]


@pytest.fixture
def pinned_admin() -> Iterator[Client]:
    # The deployed admin's whole middleware stack, with the hosts settings resolves from the
    # environment Terraform gives it. Taking them from resolve_allowed_hosts, not writing
    # them here, means the forged-host check fails if settings stops pinning.
    from django.conf import settings

    env = {
        "ENVIRONMENT": "prod",
        "SERVICE_ROLE": "admin",
        "IAP_AUDIENCE": AUD,
        "ALLOWED_HOSTS": ",".join(ADMIN_HOSTS),
    }
    middleware = list(settings.MIDDLEWARE)
    if "spending.iap.IapAuthMiddleware" not in middleware:
        auth = middleware.index("django.contrib.auth.middleware.AuthenticationMiddleware")
        middleware.insert(auth + 1, "spending.iap.IapAuthMiddleware")
    with (
        override_settings(
            MIDDLEWARE=middleware,
            IAP_AUDIENCE=AUD,
            ADMIN_EMAILS=[EMAIL],
            ROOT_URLCONF="tests.urlconfs.admin_iap",
            ALLOWED_HOSTS=resolve_allowed_hosts(env),
        ),
        patch("spending.iap.fetch_certs", return_value=CERTS),
    ):
        yield Client()


@pytest.mark.django_db
@pytest.mark.parametrize("path", ["/admin/", "/admin/login/", "/static/admin/css/base.css"])
@pytest.mark.parametrize("host", ["forged.example", "admin-123.europe-west2.run.app.evil"])
def test_admin_with_a_forged_host_never_serves_a_page(
    pinned_admin: Client, path: str, host: str
) -> None:
    # Even with a valid IAP assertion, a Host the admin doesn't own gets a 400 or 404.
    response = pinned_admin.get(path, headers=hdr(make_token()), HTTP_HOST=host)
    assert response.status_code in (400, 404)


@pytest.mark.django_db
@pytest.mark.parametrize("host", ADMIN_HOSTS)
def test_admin_answers_on_each_of_its_own_hosts(pinned_admin: Client, host: str) -> None:
    response = pinned_admin.get("/admin/", headers=hdr(make_token()), HTTP_HOST=host)
    assert response.status_code == 200
    assert "Site administration" in response.content.decode()


@override_settings(ALLOWED_HOSTS=[API], ROOT_URLCONF="tests.urlconfs.api")
def test_a_forged_host_is_refused_but_health_still_answers(client: Client) -> None:
    # Cloud Run's probes and the deploy smoke test don't send the pinned host.
    assert client.get("/api/v1/summary", HTTP_HOST="evil.example").status_code == 400
    health = client.get("/health", HTTP_HOST="evil.example")
    assert health.status_code == 200
    assert health.json()["status"] == "ok"
    assert client.get("/api/v1/summary", HTTP_HOST=API).status_code == 401


@override_settings(ALLOWED_HOSTS=[API], ROOT_URLCONF="tests.urlconfs.api")
def test_a_forged_host_is_logged_as_a_warning_without_a_stack(
    client: Client, caplog: pytest.LogCaptureFixture
) -> None:
    # Every probe with a made-up Host would otherwise open an Error Reporting event: Django
    # logs it at ERROR with the exception attached, which the formatter turns into one.
    with caplog.at_level(logging.DEBUG, logger="django.security"):
        assert client.get("/api/v1/summary", HTTP_HOST="evil.example").status_code == 400
    (record,) = [r for r in caplog.records if r.name == "django.security.DisallowedHost"]
    assert (record.levelno, record.levelname) == (logging.WARNING, "WARNING")
    assert record.exc_info is None
    payload = json.loads(JsonFormatter().format(record))
    assert payload["severity"] == "WARNING"
    assert "stack_trace" not in payload and "@type" not in payload
    assert "evil.example" in payload["message"]


def test_other_security_loggers_keep_their_level(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.DEBUG, logger="django.security"):
        logging.getLogger("django.security.SuspiciousSession").error("tampered session")
    (record,) = [r for r in caplog.records if r.name == "django.security.SuspiciousSession"]
    assert record.levelno == logging.ERROR


@pytest.mark.parametrize("environment", ["staging", "prod"])
@pytest.mark.parametrize("raw", [None, "", "  "])
def test_a_deployed_api_without_a_base_url_refuses_to_start(
    environment: str, raw: str | None
) -> None:
    env = {"ENVIRONMENT": environment, "SERVICE_ROLE": "api"}
    if raw is not None:
        env["API_BASE_URL"] = raw
    with pytest.raises(RuntimeError, match="API_BASE_URL"):
        resolve_api_base_url(env)


@pytest.mark.parametrize(
    "raw",
    [
        f"http://{API}",
        API,
        f"https://{API}/api",
        f"https://{API}?x=1",
        f"https://{API}#x",
        f"https://{API}:8080",
        "https://user@" + API,
        "https://",
    ],
)
def test_a_base_url_must_be_a_bare_https_origin(raw: str) -> None:
    with pytest.raises(RuntimeError, match="API_BASE_URL"):
        resolve_api_base_url({"API_BASE_URL": raw})


def test_a_base_url_loses_its_trailing_slash() -> None:
    env = {"ENVIRONMENT": "prod", "SERVICE_ROLE": "api", "API_BASE_URL": f" https://{API}/ "}
    assert resolve_api_base_url(env) == f"https://{API}"


@pytest.mark.parametrize(
    "env",
    [{}, {"ENVIRONMENT": "staging", "SERVICE_ROLE": "job"}, {"ENVIRONMENT": "ci"}],
)
def test_no_base_url_is_fine_off_the_deployed_api(env: dict[str, str]) -> None:
    assert resolve_api_base_url(env) == ""
