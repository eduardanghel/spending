"""Record how a connection's sync went: its status, its error code and a sync_issue alert."""

from datetime import date, datetime

from django.db import transaction

from connections.models import Connection
from notify.models import Notification

REAUTH_REQUIRED = "reauth_required"


def record_connection_failure(
    connection_id: int, code: str, *, today: date, status: str | None = None
) -> None:
    """Mark the connection failed and queue at most one notification per code and day.

    `status` overrides the status the code implies (`expired` for `reauth_required`, else
    `error`), for a caller that already knows it, such as BankSync's own connection status.
    """
    with transaction.atomic():
        connection = Connection.objects.select_related("institution").get(id=connection_id)
        if status is None:
            status = (
                Connection.Status.EXPIRED if code == REAUTH_REQUIRED else Connection.Status.ERROR
            )
        connection.status = status
        connection.last_error = code[:64]
        connection.save(update_fields=["status", "last_error", "updated_at"])
        Notification.objects.get_or_create(
            dedupe_key=f"sync_issue:{connection_id}:{code}:{today.isoformat()}",
            defaults={
                "type": Notification.Type.SYNC_ISSUE,
                "payload": {
                    "connection_id": connection_id,
                    "institution": connection.institution.name,
                    "code": code,
                },
            },
        )


def record_connection_ok(connection_id: int, now: datetime) -> None:
    connection = Connection.objects.get(id=connection_id)
    connection.status = Connection.Status.ACTIVE
    connection.last_error = ""
    connection.last_synced_at = now
    connection.save(update_fields=["status", "last_error", "last_synced_at", "updated_at"])
