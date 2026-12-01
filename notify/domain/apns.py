"""Pure APNs rules: the provider token's claims, what a response means, and the payload shape."""

import hashlib
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Any, Literal

TOKEN_BUCKET_SECONDS = 40 * 60  # Apple wants a refresh between 20 and 60 minutes


def token_iat(now: datetime) -> int:
    """`now` rounded down to a 40-minute bucket, so every process builds the same token."""
    seconds = int(now.timestamp())
    return seconds - seconds % TOKEN_BUCKET_SECONDS


def provider_claims(team_id: str, now: datetime) -> dict[str, int | str]:
    return {"iss": team_id, "iat": token_iat(now)}


class Outcome(StrEnum):
    SENT = "sent"
    DROP_DEVICE = "drop_device"
    RETRY = "retry"
    CONFIG_ERROR = "config_error"


_DEAD_TOKEN_REASONS = frozenset({"BadDeviceToken", "DeviceTokenNotForTopic"})


def outcome(status: int, reason: str) -> Outcome:
    """Map an APNs status and reason to what the sender should do. Status 0 is a transport error."""
    if status == 200:
        return Outcome.SENT
    if status == 410:
        return Outcome.DROP_DEVICE
    if status == 400 and reason in _DEAD_TOKEN_REASONS:
        return Outcome.DROP_DEVICE
    if status == 429 or status == 0 or 500 <= status < 600:
        return Outcome.RETRY
    return Outcome.CONFIG_ERROR


@dataclass(frozen=True)
class Push:
    kind: Literal["alert", "background"]
    title: str
    body: str
    link: str
    collapse_id: str


def apns_body(push: Push) -> dict[str, Any]:
    if push.kind == "background":
        return {"aps": {"content-available": 1}}
    return {
        "aps": {"alert": {"title": push.title, "body": push.body}, "sound": "default"},
        "link": push.link,
    }


def collapse_id(dedupe_key: str) -> str:
    """APNs allows 64 bytes; a hex SHA-256 is exactly that."""
    return hashlib.sha256(dedupe_key.encode()).hexdigest()[:64]
