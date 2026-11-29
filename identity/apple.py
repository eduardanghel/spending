"""Adapter: Apple's published keys and our settings, around the pure checks."""

from datetime import UTC, datetime
from functools import cache

import jwt
from django.conf import settings

from identity.domain.apple import AppleClaims, verify_identity_token

JWKS_URL = "https://appleid.apple.com/auth/keys"


@cache
def jwk_client() -> jwt.PyJWKClient:
    """One client per process, so Apple's keys are fetched once and cached."""
    return jwt.PyJWKClient(JWKS_URL, timeout=5)


def verify_apple_token(identity_token: str, nonce: str) -> AppleClaims:
    return verify_identity_token(
        identity_token,
        nonce,
        audiences=settings.APPLE_AUDIENCES,
        allowed=settings.APPLE_ALLOWED_SUBS,
        jwks=jwk_client(),
        now=datetime.now(UTC),
    )
