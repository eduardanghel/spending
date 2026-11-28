from django.conf import settings
from django.contrib import admin
from django.http import HttpRequest, HttpResponseRedirect
from django.urls import URLPattern, URLResolver, path

from spending.health import health, ready


def admin_login_redirect(request: HttpRequest) -> HttpResponseRedirect:
    """Behind IAP there is no password form. Identity comes from the verified token."""
    return HttpResponseRedirect("/admin/")


def build_urlpatterns(role: str, iap_audience: str | None = None) -> list[URLPattern | URLResolver]:
    """The public api serves no admin. Only the IAP-fronted admin service does."""
    if iap_audience is None:
        iap_audience = settings.IAP_AUDIENCE
    if role == "job":
        return []
    patterns: list[URLPattern | URLResolver] = [path("health", health), path("ready", ready)]
    if role == "admin":
        if iap_audience:
            patterns.append(path("admin/login/", admin_login_redirect))
        patterns.append(path("admin/", admin.site.urls))
    return patterns


urlpatterns = build_urlpatterns(settings.SERVICE_ROLE)
