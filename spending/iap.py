"""Trust only a verified Identity-Aware Proxy JWT, and map it to a superuser."""

import json
import logging
import threading
import time
import urllib.request
from collections.abc import Callable, Mapping

from django.conf import settings
from django.contrib.auth import get_user_model, login
from django.http import HttpRequest, HttpResponse, HttpResponseForbidden
from google.auth import exceptions as google_exceptions
from google.auth import jwt

IAP_CERTS_URL = "https://www.gstatic.com/iap/verify/public_key"
IAP_ISSUER = "https://cloud.google.com/iap"
IAP_HEADER = "X-Goog-IAP-JWT-Assertion"
# Probes and deploy smoke checks reach the container without IAP. No user data here.
OPEN_PATHS = ("/health", "/ready")
CERTS_TTL_SECONDS = 3600
CERTS_TIMEOUT_SECONDS = 5
CLOCK_SKEW_SECONDS = 30

logger = logging.getLogger("spending.iap")

_certs_lock = threading.Lock()
_certs_cache: tuple[float, Mapping[str, str]] | None = None


# google-auth messages can echo the token, so we match on them but never log them.
_FAILURE_KINDS = (
    ("expired", "token expired"),
    ("audience", "wrong audience"),
    ("signature", "bad signature"),
    ("segment", "malformed token"),
    ("not json", "malformed token"),
    ("json", "malformed token"),
    ("key id", "unknown key id"),
    ("kid", "unknown key id"),
    ("algorithm", "unsupported algorithm"),
)


def _failure_reason(exc: Exception) -> str:
    text = str(exc).lower()
    for needle, reason in _FAILURE_KINDS:
        if needle in text:
            return reason
    return f"token rejected ({type(exc).__name__})"


class IapError(Exception):
    """The IAP assertion is missing a valid signature, audience, issuer or email."""


def fetch_certs() -> Mapping[str, str]:
    """IAP's public keys by key id. Cached in-process for an hour."""
    global _certs_cache
    with _certs_lock:
        now = time.monotonic()
        if _certs_cache is not None and now - _certs_cache[0] < CERTS_TTL_SECONDS:
            return _certs_cache[1]
        if not IAP_CERTS_URL.startswith("https://"):
            raise ValueError("IAP certs URL must be https")
        with urllib.request.urlopen(IAP_CERTS_URL, timeout=CERTS_TIMEOUT_SECONDS) as response:
            certs: Mapping[str, str] = json.load(response)
        _certs_cache = (now, certs)
        return certs


def verify_iap_jwt(token: str, audience: str, certs: Mapping[str, str]) -> str:
    """Return the lower-cased email from a valid IAP token, or raise `IapError`."""
    try:
        claims = jwt.decode(
            token, certs=certs, audience=audience, clock_skew_in_seconds=CLOCK_SKEW_SECONDS
        )
    except (google_exceptions.GoogleAuthError, ValueError) as exc:
        raise IapError(_failure_reason(exc)) from None
    if claims.get("iss") != IAP_ISSUER:
        raise IapError("unexpected issuer")
    email = claims.get("email")
    if not isinstance(email, str) or not email:
        raise IapError("no email claim")
    return email.lower()


def _unverified_audience(token: str) -> str:
    """For diagnostics only. Never use this to decide anything."""
    try:
        aud = jwt.decode(token, verify=False).get("aud")
    except (google_exceptions.GoogleAuthError, ValueError):
        return "unknown"
    return aud if isinstance(aud, str) else "unknown"


def _deny(reason: str, token: str | None = None) -> HttpResponse:
    fields: dict[str, str] = {"reason": reason}
    if token is not None:
        fields["unverified_aud"] = _unverified_audience(token)
    logger.warning("IAP request denied: %s", reason, extra={"fields": fields})
    return HttpResponseForbidden("Forbidden")


class IapAuthMiddleware:
    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        if request.path in OPEN_PATHS:
            return self.get_response(request)
        token = request.headers.get(IAP_HEADER)
        if not token:
            return _deny("no assertion header")
        try:
            email = verify_iap_jwt(token, settings.IAP_AUDIENCE, fetch_certs())
        except IapError as exc:
            return _deny(str(exc), token)
        except Exception as error:
            # No exc_info: tracebacks carry exception text, which may echo the token.
            logger.warning(
                "IAP request denied: could not verify",
                extra={
                    "fields": {"reason": "verification unavailable", "error": type(error).__name__}
                },
            )
            return HttpResponseForbidden("Forbidden")
        if email not in settings.ADMIN_EMAILS:
            return _deny("email not allowed", token)
        user_model = get_user_model()
        user, created = user_model.objects.get_or_create(
            username=email,
            defaults={"email": email, "is_staff": True, "is_superuser": True},
        )
        if created:
            user.set_unusable_password()
            user.save(update_fields=["password"])
        elif not (user.is_staff and user.is_superuser):
            return _deny("existing user lacks admin flags", token)
        current = request.user
        if not (current.is_authenticated and current.pk == user.pk):
            login(request, user, backend="django.contrib.auth.backends.ModelBackend")
        return self.get_response(request)
