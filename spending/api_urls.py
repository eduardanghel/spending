"""Every /api/v1 route. Each app keeps its views in `<app>/api/`; this only includes them."""

from django.urls import URLPattern, URLResolver, include, path
from drf_spectacular.views import SpectacularAPIView

urlpatterns: list[URLPattern | URLResolver] = [
    path("auth/", include("identity.api.urls")),
    path("", include("insights.api.urls")),
    path("", include("ledger.api.urls")),
    path("", include("connections.api.urls")),
    path("", include("notify.api.urls")),
    path("", include("ops.api.urls")),
    path("schema", SpectacularAPIView.as_view(), name="schema"),
]
