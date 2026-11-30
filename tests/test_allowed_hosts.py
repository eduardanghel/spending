"""The deployed api and admin answer only on their own hosts, and /health answers on any."""

import json
import logging

import pytest
from django.test import Client, override_settings

from spending.logging import JsonFormatter
from spending.settings import resolve_allowed_hosts, resolve_api_base_url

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
