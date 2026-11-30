import os

import pytest

from tests.acceptance.conftest import Fetch, Get


def test_health_reports_the_deployed_version(get: Get) -> None:
    status, body = get("/health")
    assert status == 200
    assert body["status"] == "ok"
    assert body["version"] == os.environ["APP_VERSION"]


@pytest.mark.parametrize("path", ["/admin/", "/admin/api/docs/", "/admin/api/openapi.json"])
def test_api_does_not_serve_admin(fetch: Fetch, path: str) -> None:
    # The API service runs with SERVICE_ROLE=api, which drops the admin routes, the API
    # docs page among them.
    resp = fetch(path, follow_redirects=False)
    assert resp.status == 404
