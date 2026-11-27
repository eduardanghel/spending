import os

from django.http import HttpRequest, JsonResponse


def healthz(request: HttpRequest) -> JsonResponse:
    return JsonResponse(
        {"status": "ok", "version": os.environ.get("APP_VERSION", "dev")},
    )
