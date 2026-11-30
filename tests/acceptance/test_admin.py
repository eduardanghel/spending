import pytest

from tests.acceptance.conftest import Fetch


def test_admin_url_set(admin_url: str) -> None:
    assert admin_url.startswith("https://") or admin_url.startswith("http://")


@pytest.mark.parametrize(
    "path",
    [
        "/admin/",
        "/admin/insights/review/",
        "/admin/api/docs/",
        "/admin/api/openapi.json",
        "/static/drf_spectacular_sidecar/swagger-ui-dist/swagger-ui-bundle.js",
    ],
)
def test_admin_requires_iap(fetch: Fetch, admin_url: str, path: str) -> None:
    resp = fetch(admin_url + path, follow_redirects=False)
    headers = {k.lower(): v for k, v in resp.headers.items()}
    if resp.status == 302:
        assert "accounts.google.com" in headers.get("location", "")
    else:
        # IAP answers misconfiguration itself (a 502 with this header when the
        # project has no OAuth client), so show its body to name the cause.
        source = "IAP" if headers.get("x-goog-iap-generated-response") else "the service"
        assert resp.status in (401, 403), (
            f"unexpected status {resp.status} from {source}: {str(resp.body)[:200]}"
        )
    assert "Django administration" not in str(resp.body)
