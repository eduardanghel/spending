"""Read layer for connections."""

import re
from dataclasses import dataclass
from datetime import datetime

from connections.models import Connection

_CODE = re.compile(r"[A-Za-z0-9_:-]{1,64}")


@dataclass(frozen=True, slots=True)
class ConnectionHealth:
    id: int
    institution: str
    status: str
    last_synced_at: datetime | None
    consent_expires_at: datetime | None
    last_error_code: str | None
    connector_type: str


def error_code(last_error: str) -> str | None:
    """`last_error` is a text column that mostly holds code tokens, but can hold anything a
    provider said. Only a token that fully looks like a code leaves the building."""
    if not last_error:
        return None
    return last_error if _CODE.fullmatch(last_error) else "unknown"


def connection_health() -> list[ConnectionHealth]:
    rows = Connection.objects.select_related("institution").order_by("institution__name", "id")
    return [
        ConnectionHealth(
            id=c.pk,
            institution=c.institution.name,
            status=c.status,
            last_synced_at=c.last_synced_at,
            consent_expires_at=c.consent_expires_at,
            last_error_code=error_code(c.last_error),
            connector_type=c.institution.connector_type,
        )
        for c in rows
    ]
