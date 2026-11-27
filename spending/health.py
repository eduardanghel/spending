import os

from django.http import HttpRequest, JsonResponse


def health(request: HttpRequest) -> JsonResponse:
    return JsonResponse(
        {"status": "ok", "version": os.environ.get("APP_VERSION", "dev")},
    )
