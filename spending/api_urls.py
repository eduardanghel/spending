"""Every /api/v1 route. Each app keeps its views in `<app>/api/`; this only includes them."""

from django.urls import URLResolver, include, path

urlpatterns: list[URLResolver] = [
    path("auth/", include("identity.api.urls")),
]
