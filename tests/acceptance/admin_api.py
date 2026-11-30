"""The checks that the admin service serves no /api/v1, shared with their unit tests."""

from tests.acceptance.fetching import Response


def assert_admin_refused_api(resp: Response) -> None:
    """The live leg: nobody without IAP access reaches /api/v1 on the admin service.

    IAP answers unauthenticated requests itself, so its refusal says nothing about Django's
    routes; `assert_role_has_no_api` covers those. If the request did reach Django, only a
    404 shows the API isn't mounted (a 401 would be the API's own auth answering).
    """
    headers = {k.lower(): v for k, v in resp.headers.items()}
    if headers.get("x-goog-iap-generated-response"):
        assert resp.status in (302, 401, 403), f"IAP answered /api/v1 with {resp.status}"
    else:
        assert resp.status == 404, (
            f"the admin service itself answered /api/v1 with {resp.status}, expected 404"
        )


def assert_role_has_no_api(role: str) -> None:
    """The routing leg: this image, run with the admin service's role, has no /api/v1."""
    from django.urls import Resolver404, URLResolver
    from django.urls.resolvers import RegexPattern

    import spending.urls

    assert role == "admin", f"the admin service runs with SERVICE_ROLE={role!r}, not 'admin'"
    patterns = spending.urls.build_urlpatterns(role, iap_audience="acceptance")
    resolver = URLResolver(RegexPattern(r"^/"), patterns)
    resolver.resolve("/admin/")  # proves the resolver sees the admin's real routes
    try:
        match = resolver.resolve("/api/v1/auth/me")
    except Resolver404:
        return
    raise AssertionError(f"the admin's routes serve /api/v1/auth/me ({match.view_name})")
