"""Checks on a Sign in with Apple identity token. Pure: no Django, no network.

The caller supplies the key lookup, so the same code runs against Apple's JWKS in the
app and against a local key in tests. A refusal carries a short code and never the
token or the Apple `sub`.
"""

import hashlib
import hmac
from collections.abc import Collection
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

import jwt

from spending.errors import SafeError

ISSUER = "https://appleid.apple.com"
_REQUIRED = ["exp", "iat", "sub", "aud", "iss"]
# How far in the future `iat` may be before we call the token bad. Covers clock drift.
_IAT_LEEWAY = timedelta(minutes=2)


class SignInRefused(SafeError):
    """The identity token was refused. `code` says why; the message is only the code."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class AppleClaims:
    sub: str


class _SigningKey(Protocol):
    @property
    def key(self) -> Any: ...


class KeyLookup(Protocol):
    """Matches `jwt.PyJWKClient`: finds the signing key named in the token's header."""

    def get_signing_key_from_jwt(self, token: str) -> _SigningKey: ...


def verify_identity_token(
    token: str,
    nonce: str,
    *,
    audiences: Collection[str],
    allowed: Collection[str],
    jwks: KeyLookup,
    now: datetime,
) -> AppleClaims:
    if not audiences:
        raise SignInRefused("not_configured")

    if not token.isascii():
        raise SignInRefused("bad_token")
    try:
        header = jwt.get_unverified_header(token)
    except jwt.PyJWTError:
        raise SignInRefused("bad_token") from None
    if header.get("alg") != "RS256":
        # Never let the token pick its own algorithm (algorithm confusion).
        raise SignInRefused("bad_token")

    try:
        signing_key = jwks.get_signing_key_from_jwt(token).key
    except Exception:
        raise SignInRefused("bad_signature") from None

    try:
        claims = jwt.decode(
            token,
            signing_key,
            algorithms=["RS256"],
            audience=list(audiences),
            issuer=ISSUER,
            # Time is checked below against `now`, so tests control it.
            options={
                "require": _REQUIRED,
                "verify_exp": False,
                "verify_iat": False,
                "verify_nbf": False,
            },
        )
    except jwt.InvalidSignatureError:
        raise SignInRefused("bad_signature") from None
    except jwt.InvalidIssuerError:
        raise SignInRefused("bad_issuer") from None
    except jwt.InvalidAudienceError:
        raise SignInRefused("bad_audience") from None
    except jwt.PyJWTError:
        raise SignInRefused("bad_token") from None

    exp, iat, sub = claims["exp"], claims["iat"], claims["sub"]
    if not (type(exp) is int and type(iat) is int):
        raise SignInRefused("bad_token")
    if not isinstance(sub, str) or not sub:
        raise SignInRefused("bad_token")
    try:
        expires = datetime.fromtimestamp(exp, UTC)
        issued = datetime.fromtimestamp(iat, UTC)
    except (OverflowError, ValueError, OSError):
        raise SignInRefused("bad_token") from None
    if expires <= now:
        raise SignInRefused("expired")
    if issued > now + _IAT_LEEWAY:
        raise SignInRefused("bad_token")

    claimed = claims.get("nonce")
    try:
        expected = hashlib.sha256(nonce.encode()).hexdigest()
    except UnicodeEncodeError:
        raise SignInRefused("bad_nonce") from None
    if not isinstance(claimed, str) or not hmac.compare_digest(claimed.encode(), expected.encode()):
        raise SignInRefused("bad_nonce")

    if sub not in allowed:
        raise SignInRefused("not_allowed")
    return AppleClaims(sub=sub)
