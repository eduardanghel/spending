"""The APNs HTTP/2 client. Pure rules live in `notify.domain.apns`; this file does the I/O."""

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta

import httpx
import jwt
from django.conf import settings

from notify.domain.apns import Outcome, Push, apns_body, outcome, provider_claims, token_iat

logger = logging.getLogger(__name__)

HOSTS = {
    "production": "https://api.push.apple.com",
    "sandbox": "https://api.sandbox.push.apple.com",
}
EXPIRY = timedelta(hours=24)


@dataclass(frozen=True)
class ApnsResult:
    status: int
    reason: str
    outcome: Outcome


def apns_enabled() -> bool:
    return bool(settings.APNS_KEY_ID and settings.APNS_TEAM_ID and settings.APNS_TOPIC)


def build_http() -> httpx.Client:
    return httpx.Client(http2=True, timeout=httpx.Timeout(10.0))


class ApnsClient:
    def __init__(self, key_pem: str, key_id: str, team_id: str, topic: str, http: httpx.Client):
        self._key_pem = key_pem
        self._key_id = key_id
        self._team_id = team_id
        self._topic = topic
        self._http = http
        self._jwt: tuple[int, str] | None = None

    def _provider_token(self, now: datetime) -> str:
        """One token per 40-minute bucket, so Apple sees a steady refresh rate."""
        iat = token_iat(now)
        if self._jwt is None or self._jwt[0] != iat:
            token = jwt.encode(
                provider_claims(self._team_id, now),
                self._key_pem,
                algorithm="ES256",
                headers={"kid": self._key_id},
            )
            self._jwt = (iat, token)
        return self._jwt[1]

    def check(self, now: datetime) -> None:
        """Sign the provider token, so a key that can't sign fails before any row is claimed."""
        self._provider_token(now)

    def send(self, token: str, environment: str, push: Push, now: datetime) -> ApnsResult:
        headers = {
            "authorization": f"bearer {self._provider_token(now)}",
            "apns-topic": self._topic,
            "apns-push-type": push.kind,
            "apns-priority": "10" if push.kind == "alert" else "5",
            "apns-collapse-id": push.collapse_id,
            "apns-expiration": str(int((now + EXPIRY).timestamp())),
        }
        url = f"{HOSTS[environment]}/3/device/{token}"
        try:
            response = self._http.post(url, headers=headers, json=apns_body(push))
        except httpx.HTTPError as exc:
            logger.warning("APNs transport error: %s", type(exc).__name__)
            return ApnsResult(0, "", Outcome.RETRY)
        reason = ""
        if response.status_code != 200:
            try:
                body = response.json()
                reason = str(body.get("reason", "")) if isinstance(body, dict) else ""
            except ValueError:
                reason = ""
        return ApnsResult(response.status_code, reason, outcome(response.status_code, reason))
