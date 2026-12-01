"""The API docs page on the admin service: Swagger UI over the live and planned schema,
for staff only, with its assets served by us rather than a CDN."""

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.http import HttpRequest, HttpResponse
from django.test import Client, RequestFactory, override_settings
from django.urls import Resolver404, resolve

from spending import api_docs

pytestmark = pytest.mark.django_db

PAGE = "/admin/api/docs/"
ASSETS = [
    "drf_spectacular_sidecar/swagger-ui-dist/swagger-ui-bundle.js",
    "drf_spectacular_sidecar/swagger-ui-dist/swagger-ui-standalone-preset.js",
    "drf_spectacular_sidecar/swagger-ui-dist/swagger-ui.css",
    "admin/css/base.css",
]
SCRIPT = "import json; from django.conf import settings; print(json.dumps(settings.MIDDLEWARE))"
SCHEMA = "/admin/api/openapi.json"


@pytest.fixture
def admin_urls() -> Any:
    with override_settings(ROOT_URLCONF="tests.urlconfs.admin"):
        yield


@pytest.fixture
def staff(client: Client) -> Client:
    user = get_user_model().objects.create_superuser("staff", "staff@example.com", "pw")
    client.force_login(user)
    return client


@pytest.mark.usefixtures("admin_urls")
def test_page_loads_swagger_ui_from_our_own_static_files(staff: Client) -> None:
    resp = staff.get(PAGE)
    assert resp.status_code == 200
    html = resp.content.decode()
    for name in ASSETS[:3]:
        assert f"/static/{name}" in html
    assert "cdn.jsdelivr.net" not in html
    assert f'"{SCHEMA}"' in html


@pytest.mark.usefixtures("admin_urls")
def test_page_turns_off_try_it_out(staff: Client) -> None:
    """The admin origin has no /api/v1 and no access token, so requests would only fail."""
    html = staff.get(PAGE).content.decode()
    assert '"supportedSubmitMethods": []' in html


@pytest.mark.usefixtures("admin_urls")
def test_schema_is_the_merged_document(staff: Client) -> None:
    resp = staff.get(SCHEMA)
    assert resp.status_code == 200
    assert resp["Content-Type"] == "application/json"
    doc = json.loads(resp.content)
    assert doc == json.loads(json.dumps(api_docs.merged_schema()))
    assert "/api/v1/summary" in doc["paths"]
    # Live now. tests/api/test_api_docs.py checks that planned operations are merged in.
    assert doc["paths"]["/api/v1/imports"]["post"]["tags"] == ["imports"]


@pytest.mark.usefixtures("admin_urls")
@pytest.mark.parametrize("url", [PAGE, SCHEMA])
def test_anonymous_is_sent_to_the_admin_login(client: Client, url: str) -> None:
    resp = client.get(url)
    assert resp.status_code == 302
    assert resp["Location"].startswith("/admin/login/")


@pytest.mark.usefixtures("admin_urls")
@pytest.mark.parametrize("url", [PAGE, SCHEMA])
def test_a_user_who_is_not_staff_is_refused(client: Client, url: str) -> None:
    user = get_user_model().objects.create_user("someone", "someone@example.com", "pw")
    client.force_login(user)
    resp = client.get(url)
    assert resp.status_code == 302
    assert resp["Location"].startswith("/admin/login/")


@pytest.mark.parametrize("role", ["api", "job"])
@pytest.mark.parametrize("url", [PAGE, SCHEMA])
def test_only_the_admin_service_serves_the_docs(role: str, url: str) -> None:
    with pytest.raises(Resolver404):
        resolve(url, urlconf=f"tests.urlconfs.{role}")


def test_deployed_admin_service_serves_static_files_and_the_others_do_not() -> None:
    """Swagger UI's assets (and the admin's own CSS) need a server when deployed, where
    Django doesn't serve static files. Only the admin service gets one, and it sits
    behind the in-app IAP check so `/static/*` is gated like every other admin path."""

    def middleware(role: str) -> list[str]:
        env = {
            **os.environ,
            "ENVIRONMENT": "staging",
            "SERVICE_ROLE": role,
            "DJANGO_SETTINGS_MODULE": "spending.settings",
            "DJANGO_SECRET_KEY": "test-only",
            "ALLOWED_HOSTS": "api.example",
            "API_BASE_URL": "https://api.example",
            "IAP_AUDIENCE": "/projects/1/locations/europe-west2/services/admin",
        }
        out = subprocess.run(  # noqa: S603  # our own interpreter and a fixed script
            [sys.executable, "-c", SCRIPT],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        result: list[str] = json.loads(out)
        return result

    admin = middleware("admin")
    assert admin[admin.index("spending.iap.IapAuthMiddleware") + 1] == (
        "whitenoise.middleware.WhiteNoiseMiddleware"
    )
    for role in ("api", "job"):
        assert "whitenoise.middleware.WhiteNoiseMiddleware" not in middleware(role)


def test_collected_static_files_serve_what_the_page_names(tmp_path: Path) -> None:
    """As in the image: `collectstatic` at build, then WhiteNoise serves STATIC_ROOT."""
    from whitenoise.middleware import WhiteNoiseMiddleware

    def not_found(request: HttpRequest) -> HttpResponse:
        return HttpResponse(status=404)

    with override_settings(STATIC_ROOT=tmp_path):
        call_command("collectstatic", interactive=False, verbosity=0)
        served = WhiteNoiseMiddleware(not_found)
        for name in ASSETS:
            resp = served(RequestFactory().get(f"/static/{name}"))
            assert resp.status_code == 200, name
