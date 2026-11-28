from django.conf import settings
from django.contrib import admin
from django.urls import URLPattern, URLResolver, path

from spending.health import health, ready


def build_urlpatterns(role: str) -> list[URLPattern | URLResolver]:
    """The public api serves no admin. Only the IAP-fronted admin service does."""
    if role == "job":
        return []
    patterns: list[URLPattern | URLResolver] = [path("health", health), path("ready", ready)]
    if role == "admin":
        patterns.append(path("admin/", admin.site.urls))
    return patterns


urlpatterns = build_urlpatterns(settings.SERVICE_ROLE)
