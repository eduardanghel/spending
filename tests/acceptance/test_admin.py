import os

import pytest

from tests.acceptance.conftest import Fetch


@pytest.fixture(scope="session")
def admin_url() -> str:
    url = os.environ.get("ADMIN_URL", "")
    if not url:
        pytest.fail(
            "ADMIN_URL is not set; Terraform sets it on the acceptance job, "
            "so the admin service is missing or the job is stale"
        )
    return url.rstrip("/")


def test_admin_url_set(admin_url: str) -> None:
    assert admin_url.startswith("https://") or admin_url.startswith("http://")


def test_admin_requires_iap(fetch: Fetch, admin_url: str) -> None:
    resp = fetch(admin_url + "/admin/", follow_redirects=False)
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
