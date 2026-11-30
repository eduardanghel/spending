from django.conf import settings
from django.contrib import admin
from django.http import HttpRequest, HttpResponseRedirect
from django.urls import URLPattern, URLResolver, include, path

from insights.admin import review_urls
from spending import api_docs
from spending.health import health, ready


def admin_login_redirect(request: HttpRequest) -> HttpResponseRedirect:
    """Behind IAP there is no password form. Identity comes from the verified token."""
    return HttpResponseRedirect("/admin/")


def build_urlpatterns(role: str, iap_audience: str | None = None) -> list[URLPattern | URLResolver]:
    """The public api serves no admin, and only it serves /api/v1. The IAP-fronted admin
    service serves the admin."""
    if iap_audience is None:
        iap_audience = settings.IAP_AUDIENCE
    if role == "job":
        return []
    patterns: list[URLPattern | URLResolver] = [path("health", health), path("ready", ready)]
    if role == "admin":
        if iap_audience:
            patterns.append(path("admin/login/", admin_login_redirect))
        patterns.append(path("admin/insights/", include(review_urls())))
        patterns.append(path("admin/api/", include(api_docs.urls())))
        patterns.append(path("admin/", admin.site.urls))
    if role == "api":
        patterns.append(path("api/v1/", include("spending.api_urls")))
    return patterns


urlpatterns = build_urlpatterns(settings.SERVICE_ROLE)
