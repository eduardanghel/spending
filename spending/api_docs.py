"""The API reference shown on the admin service: the live schema plus what is planned.

`openapi.yaml` is generated from the code (a test keeps it current) and is the contract
for the Swift client. `openapi.planned.yaml` is written by hand from docs/spec.md. The docs
page shows both in one document, with planned endpoints under their own tag.
"""

import copy
from functools import cache
from pathlib import Path
from typing import Any

import yaml
from django.conf import settings
from django.contrib import admin
from django.http import HttpRequest, JsonResponse
from django.urls import URLPattern, path, reverse
from drf_spectacular.views import SpectacularSwaggerView
from rest_framework.permissions import AllowAny
from rest_framework.request import Request

PLANNED_TAG = {
    "name": "planned",
    "description": (
        "Not served yet. These are in docs/spec.md and shown so the app can be designed "
        "against them. Each says which milestone and issue will build it, and its shape may "
        "change before it ships."
    ),
}
METHODS = ("get", "put", "post", "patch", "delete")
TOKEN: list[dict[str, list[str]]] = [{"bearerAuth": []}]


def _load(name: str) -> dict[str, Any]:
    doc: dict[str, Any] = yaml.safe_load((Path(settings.BASE_DIR) / name).read_text())
    return doc


def merge(live: dict[str, Any], planned: dict[str, Any]) -> dict[str, Any]:
    """A copy of `live` with `planned`'s operations and schemas added. Raises ValueError
    if `planned` repeats a live operation or schema, because the live one would be hidden
    or overwritten."""
    doc = copy.deepcopy(live)
    paths: dict[str, Any] = doc.setdefault("paths", {})
    for route, item in planned.get("paths", {}).items():
        for method in METHODS:
            if method in item and method in paths.get(route, {}):
                raise ValueError(f"{method.upper()} {route} is live, so it can't be planned")
        for method, op in item.items():
            if method in METHODS:
                op = copy.deepcopy(op)
                op.setdefault("security", TOKEN)
                paths.setdefault(route, {})[method] = op
    schemas: dict[str, Any] = doc.setdefault("components", {}).setdefault("schemas", {})
    for name, schema in planned.get("components", {}).get("schemas", {}).items():
        if name in schemas:
            raise ValueError(f"schema {name} is live, so it can't be planned")
        schemas[name] = copy.deepcopy(schema)
    doc.setdefault("tags", []).append(PLANNED_TAG)
    return doc


@cache
def merged_schema() -> dict[str, Any]:
    """Read once per process: both files ship in the image and never change under it."""
    return merge(_load("openapi.yaml"), _load("openapi.planned.yaml"))


class DocsPage(SpectacularSwaggerView):
    """Swagger UI. The admin site's login wraps it (see `urls`), so DRF itself checks
    nothing. Its assets come from drf-spectacular-sidecar through our own static files."""

    authentication_classes: list[type] = []
    permission_classes = [AllowAny]
    title = "Spending API"

    def _get_schema_url(self, request: Request) -> str:
        return reverse("api_docs_schema")


def schema_json(request: HttpRequest) -> JsonResponse:
    return JsonResponse(merged_schema())


def urls() -> list[URLPattern]:
    """Mounted at /admin/api/ on the admin service only. `admin_view` sends anyone who
    isn't active staff to the admin login, which behind IAP means an allowlisted email."""
    return [
        path("docs/", admin.site.admin_view(DocsPage.as_view()), name="api_docs"),
        path("openapi.json", admin.site.admin_view(schema_json), name="api_docs_schema"),
    ]
