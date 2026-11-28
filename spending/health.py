import logging
import os

from django.db import DatabaseError, connection, transaction
from django.http import HttpRequest, JsonResponse

logger = logging.getLogger("spending.health")


def health(request: HttpRequest) -> JsonResponse:
    return JsonResponse(
        {"status": "ok", "version": os.environ.get("APP_VERSION", "dev")},
    )


def ready(request: HttpRequest) -> JsonResponse:
    """Prove the database is reachable. Unlike /health, this touches the DB."""
    try:
        with transaction.atomic(), connection.cursor() as cursor:
            cursor.execute("SET LOCAL statement_timeout = 3000")
            cursor.execute("SELECT 1")
            cursor.fetchone()
    except DatabaseError as exc:
        # Class name only: the message can carry hostnames or credentials.
        logger.warning(
            "readiness check failed: %s",
            type(exc).__name__,
            extra={"fields": {"error_class": type(exc).__name__}},
        )
        return JsonResponse({"status": "unavailable", "db": "error"}, status=503)
    return JsonResponse({"status": "ok", "db": "ok"})
