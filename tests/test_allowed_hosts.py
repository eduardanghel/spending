"""The deployed api answers only on its own hosts, and /health answers on any."""

import pytest
from django.test import Client, override_settings

from spending.settings import resolve_allowed_hosts

API = "api-123.europe-west2.run.app"


@pytest.mark.parametrize("environment", ["staging", "prod"])
@pytest.mark.parametrize("raw", [None, "", " , ", "*", f"{API},*"])
def test_a_deployed_api_without_pinned_hosts_refuses_to_start(
    environment: str, raw: str | None
) -> None:
    env = {"ENVIRONMENT": environment, "SERVICE_ROLE": "api"}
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
        {"ENVIRONMENT": "staging", "SERVICE_ROLE": "admin", "IAP_AUDIENCE": "x"},
    ],
)
def test_everything_else_defaults_to_any_host(env: dict[str, str]) -> None:
    # Local runs, tests, jobs (no HTTP ingress) and the IAP-fronted admin.
    assert resolve_allowed_hosts(env) == ["*"]


@override_settings(ALLOWED_HOSTS=[API], ROOT_URLCONF="tests.urlconfs.api")
def test_a_forged_host_is_refused_but_health_still_answers(client: Client) -> None:
    # Cloud Run's probes and the deploy smoke test don't send the pinned host.
    assert client.get("/api/v1/summary", HTTP_HOST="evil.example").status_code == 400
    health = client.get("/health", HTTP_HOST="evil.example")
    assert health.status_code == 200
    assert health.json()["status"] == "ok"
    assert client.get("/api/v1/summary", HTTP_HOST=API).status_code == 401
