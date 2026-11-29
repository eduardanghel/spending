"""The acceptance check that the admin service has no /api/v1 must be able to fail.

IAP answers every unauthenticated request to the admin service before Django sees it, so
a check that only asks for "not 2xx" passes whatever Django would have done.
"""

from collections.abc import Callable

import pytest
from django.urls import URLPattern, URLResolver, include, path

import spending.urls
from tests.acceptance.conftest import Response
from tests.acceptance.test_api_auth import assert_admin_refused_api, assert_role_has_no_api

IAP_302 = Response(
    302,
    {"X-Goog-IAP-Generated-Response": "true", "Location": "https://accounts.google.com/o/oauth2"},
    "",
)


def test_iap_refusal_passes() -> None:
    assert_admin_refused_api(IAP_302)


@pytest.mark.parametrize("status", [200, 401, 403])
def test_django_answer_other_than_404_fails(status: int) -> None:
    # With IAP out of the way, a 401 means Django routed the request to the API's auth.
    with pytest.raises(AssertionError):
        assert_admin_refused_api(Response(status, {}, {"detail": "x"}))


def test_django_404_passes() -> None:
    assert_admin_refused_api(Response(404, {}, "Not Found"))


def test_admin_role_passes() -> None:
    assert_role_has_no_api("admin")


@pytest.mark.parametrize("role", ["api", "job", ""])
def test_any_other_deployed_role_fails(role: str) -> None:
    with pytest.raises(AssertionError):
        assert_role_has_no_api(role)


def test_api_mounted_on_admin_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    real: Callable[..., list[URLPattern | URLResolver]] = spending.urls.build_urlpatterns

    def leaky(role: str, iap_audience: str | None = None) -> list[URLPattern | URLResolver]:
        return [*real(role, iap_audience), path("api/v1/", include("spending.api_urls"))]

    monkeypatch.setattr(spending.urls, "build_urlpatterns", leaky)
    with pytest.raises(AssertionError):
        assert_role_has_no_api("admin")
