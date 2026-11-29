"""Our own API tokens: a 15-minute access JWT and a rotating 30-day refresh token.

Refresh tokens rotate within a family. Presenting one that was already used means it
was copied, so the whole family is revoked. Logs carry the outcome code only, never a
token or the Apple `sub`.
"""

import hashlib
import hmac
import logging
import secrets
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import jwt
from django.conf import settings
from django.contrib.auth.models import User
from django.db import connection, transaction
from django.utils import timezone

from identity.apple import verify_apple_token
from identity.domain.apple import SignInRefused
from identity.models import RefreshToken
from spending.errors import SafeError

logger = logging.getLogger(__name__)

ACCESS_TTL = timedelta(minutes=15)
REFRESH_TTL = timedelta(days=30)
ISSUER = "spending"
AUDIENCE = "api"
_REQUIRED = ["sub", "typ", "iss", "aud", "iat", "exp"]


class TokenRefused(SafeError):
    """An access or refresh token was refused. `code` says why; the message is only the code."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class TokenPair:
    access: str
    refresh: str
    access_expires_in: int


def access_key() -> bytes:
    """Derived from SECRET_KEY, so no new secret, and a leaked token can't be used to forge
    anything else signed with SECRET_KEY (sessions, password resets)."""
    return hmac.new(settings.SECRET_KEY.encode(), b"identity.access-token", hashlib.sha256).digest()


def _hash(token: str) -> str:
    # Callers pass ASCII only; a non-ASCII string can't match a stored token anyway.
    return hashlib.sha256(token.encode("utf-8", "replace")).hexdigest()


def issue_tokens(
    user: User, *, family: uuid.UUID | None = None, now: datetime | None = None
) -> TokenPair:
    now = now or timezone.now()
    access = jwt.encode(
        {
            "sub": str(user.id),
            "typ": "access",
            "iss": ISSUER,
            "aud": AUDIENCE,
            "iat": int(now.timestamp()),
            "exp": int((now + ACCESS_TTL).timestamp()),
        },
        access_key(),
        algorithm="HS256",
    )
    refresh_token = secrets.token_urlsafe(32)
    RefreshToken.objects.create(
        user=user,
        family=family or uuid.uuid4(),
        token_hash=_hash(refresh_token),
        expires_at=now + REFRESH_TTL,
    )
    return TokenPair(access, refresh_token, int(ACCESS_TTL.total_seconds()))


def decode_access(token: str, *, now: datetime) -> int:
    """The user id in a valid access token, judged at `now`."""
    if not token.isascii():
        raise TokenRefused("bad_token")
    try:
        claims = jwt.decode(
            token,
            access_key(),
            algorithms=["HS256"],
            audience=AUDIENCE,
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
        raise TokenRefused("bad_signature") from None
    except jwt.PyJWTError:
        raise TokenRefused("bad_token") from None

    exp, sub = claims["exp"], claims["sub"]
    if claims["typ"] != "access" or type(exp) is not int or not isinstance(sub, str):
        raise TokenRefused("bad_token")
    if not sub.isascii() or not sub.isdigit():
        raise TokenRefused("bad_token")
    try:
        expires = datetime.fromtimestamp(exp, UTC)
    except (OverflowError, ValueError, OSError):
        raise TokenRefused("bad_token") from None
    if expires <= now:
        raise TokenRefused("expired")
    return int(sub)


def sign_in_with_apple(identity_token: str, nonce: str) -> TokenPair:
    try:
        claims = verify_apple_token(identity_token, nonce)
    except SignInRefused as exc:
        logger.info("apple sign-in: %s", exc.code)
        raise
    user, created = User.objects.get_or_create(
        username=f"apple:{claims.sub}", defaults={"is_staff": False, "is_superuser": False}
    )
    if created:
        user.set_unusable_password()
        user.save(update_fields=["password"])
    if not user.is_active:
        logger.info("apple sign-in: inactive")
        raise TokenRefused("inactive")
    pair = issue_tokens(user)
    logger.info("apple sign-in: ok")
    return pair


def _revoke_family(family: uuid.UUID, now: datetime) -> None:
    RefreshToken.objects.filter(family=family, revoked_at=None).update(revoked_at=now)


def _lock_family(family: uuid.UUID) -> None:
    """Serialise every rotation and revocation of one family, until the transaction ends.

    Locking only the presented row isn't enough: a revoking UPDATE that starts while another
    transaction is rotating B -> C waits for B but never sees C, so C would stay live.
    """
    with connection.cursor() as cursor:
        cursor.execute(
            "select pg_advisory_xact_lock(hashtext('identity.family:' || %s))", [str(family)]
        )


def _family_of(token_hash: str) -> uuid.UUID | None:
    # A token's family never changes, so it can be read before taking the lock.
    return (
        RefreshToken.objects.filter(token_hash=token_hash).values_list("family", flat=True).first()
    )


def _rotate(token: str, now: datetime) -> TokenPair | TokenRefused:
    """One attempt, in its own transaction. A refusal is returned, not raised, so the
    family revocation on reuse commits instead of rolling back with the exception."""
    token_hash = _hash(token)
    family = _family_of(token_hash)
    if family is None:
        return TokenRefused("unknown")
    with transaction.atomic():
        _lock_family(family)
        # Re-read under the lock: another rotation may have used or revoked it meanwhile.
        row = (
            RefreshToken.objects.select_for_update(of=("self",))
            .select_related("user")
            .filter(token_hash=token_hash)
            .first()
        )
        if row is None:  # its user was deleted meanwhile
            return TokenRefused("unknown")
        if row.revoked_at is not None:
            return TokenRefused("revoked")
        if row.used_at is not None:
            _revoke_family(row.family, now)
            return TokenRefused("reused")
        if row.expires_at <= now:
            return TokenRefused("expired")
        if not row.user.is_active:
            return TokenRefused("inactive")
        row.used_at = now
        row.save(update_fields=["used_at"])
        return issue_tokens(row.user, family=row.family, now=now)


def refresh(token: str, *, now: datetime | None = None) -> TokenPair:
    outcome = _rotate(token, now or timezone.now())
    if isinstance(outcome, TokenRefused):
        logger.info("token refresh: %s", outcome.code)
        raise outcome
    logger.info("token refresh: ok")
    return outcome


def logout(token: str) -> None:
    """Revoke the token's family. An unknown token does nothing, and says nothing."""
    family = _family_of(_hash(token))
    if family is not None:
        with transaction.atomic():
            _lock_family(family)
            _revoke_family(family, timezone.now())
    logger.info("logout: %s", "ok" if family is not None else "unknown")
