"""Settings come from the environment. See .env.example for local defaults."""

import os
import re
from collections.abc import Mapping
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import dj_database_url
import django_stubs_ext
from django.core.exceptions import ImproperlyConfigured

from spending.logging import logging_config
from spending.money import currency_code

# Lets `admin.ModelAdmin[Model]` and other stub generics work at runtime.
django_stubs_ext.monkeypatch()

BASE_DIR = Path(__file__).resolve().parent.parent

ENVIRONMENT = os.environ.get("ENVIRONMENT", "local")  # local | ci | staging | prod
DEBUG = os.environ.get("DEBUG", "false").lower() == "true"
SECRET_KEY = os.environ.get("DJANGO_SECRET_KEY", "")
if not SECRET_KEY:
    if ENVIRONMENT in ("staging", "prod"):
        raise RuntimeError("DJANGO_SECRET_KEY must be set outside local/ci")
    SECRET_KEY = "insecure-local-only"  # noqa: S105

SERVICE_ROLES = frozenset({"api", "admin", "job"})


def resolve_service_role(env: Mapping[str, str]) -> str:
    """Which routes this process serves. Unset means admin locally and api when deployed."""
    default = "admin" if env.get("ENVIRONMENT", "local") in ("local", "ci") else "api"
    role = env.get("SERVICE_ROLE") or default
    if role not in SERVICE_ROLES:
        raise RuntimeError(f"SERVICE_ROLE must be one of {sorted(SERVICE_ROLES)}")
    return role


def check_iap_audience(env: Mapping[str, str]) -> None:
    """A deployed admin must never run without IAP token verification."""
    if (
        resolve_service_role(env) == "admin"
        and env.get("ENVIRONMENT", "local") in ("staging", "prod")
        and not env.get("IAP_AUDIENCE")
    ):
        raise RuntimeError("IAP_AUDIENCE must be set for the admin service in staging/prod")


SERVICE_ROLE = resolve_service_role(os.environ)
check_iap_audience(os.environ)
IAP_AUDIENCE = os.environ.get("IAP_AUDIENCE", "")
_admin_emails = os.environ.get("ADMIN_EMAILS", "").split(",")
ADMIN_EMAILS = [e.strip().lower() for e in _admin_emails if e.strip()]


def resolve_allowed_hosts(env: Mapping[str, str]) -> list[str]:
    """The hosts Django answers on. The deployed api and admin must name their own, so a
    forged Host gets a 400 whatever sits in front of them. Local runs, tests and jobs (which
    take no HTTP traffic) may answer on any host."""
    hosts = [h.strip() for h in env.get("ALLOWED_HOSTS", "").split(",") if h.strip()]
    deployed = env.get("ENVIRONMENT", "local") in ("staging", "prod")
    role = resolve_service_role(env)
    if deployed and role in ("api", "admin") and (not hosts or "*" in hosts):
        raise RuntimeError(f"ALLOWED_HOSTS must name the {role}'s own hosts in staging/prod")
    return hosts or ["*"]


ALLOWED_HOSTS = resolve_allowed_hosts(os.environ)


def resolve_api_base_url(env: Mapping[str, str]) -> str:
    """The api's canonical https origin, which every absolute link it hands out starts with,
    whatever Host, port or scheme the request came in on. A deployed api must have one.
    Empty means local dev, where links follow the request."""
    raw = env.get("API_BASE_URL", "").strip()
    deployed = env.get("ENVIRONMENT", "local") in ("staging", "prod")
    if not raw:
        if deployed and resolve_service_role(env) == "api":
            raise RuntimeError("API_BASE_URL must be set for the api in staging/prod")
        return ""
    url = raw.removesuffix("/")
    parts = urlsplit(url)
    if (
        parts.scheme != "https"
        or not parts.hostname
        or parts.netloc != parts.hostname
        or parts.path
        or parts.query
        or parts.fragment
        or url.endswith(("?", "#"))
    ):
        raise RuntimeError(f"API_BASE_URL must be a bare https origin, got {raw!r}")
    return url


API_BASE_URL = resolve_api_base_url(os.environ)
CSRF_TRUSTED_ORIGINS = [o for o in os.environ.get("CSRF_TRUSTED_ORIGINS", "").split(",") if o]
SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "django.contrib.postgres",
    "rest_framework",
    "drf_spectacular",
    "drf_spectacular_sidecar",
    "connections",
    "ledger",
    "insights",
    "notify",
    "ops",
    "identity",
]

MIDDLEWARE = [
    "spending.middleware.TraceMiddleware",
    # Before anything reads the Host header, so probes and smoke tests needn't send one
    # that ALLOWED_HOSTS knows.
    "spending.middleware.HealthMiddleware",
    "django.middleware.security.SecurityMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

if IAP_AUDIENCE:
    MIDDLEWARE.insert(
        MIDDLEWARE.index("django.contrib.auth.middleware.AuthenticationMiddleware") + 1,
        "spending.iap.IapAuthMiddleware",
    )

# Django serves no static files when deployed. The admin service needs its CSS and the
# API docs page's Swagger UI assets, so WhiteNoise serves them there. It sits after the
# in-app IAP check, so `/static/*` gets the same verified-JWT gate as the rest of the
# service (settings refuse to start a deployed admin without IAP_AUDIENCE). The api and
# job services have no pages, so they serve none. Locally `runserver` serves them with
# DEBUG on.
if SERVICE_ROLE == "admin" and ENVIRONMENT in ("staging", "prod"):
    MIDDLEWARE.insert(
        MIDDLEWARE.index("spending.iap.IapAuthMiddleware") + 1,
        "whitenoise.middleware.WhiteNoiseMiddleware",
    )

ROOT_URLCONF = "spending.urls"
WSGI_APPLICATION = "spending.wsgi.application"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ],
        },
    },
]

DATABASES = {
    "default": dj_database_url.config(
        default="postgres://spending:spending@localhost:5432/spending",
        conn_max_age=60,
        conn_health_checks=True,
    )
}
DATABASES["default"].setdefault("OPTIONS", {})["connect_timeout"] = 5
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

# IAM role the API connects as. Empty locally; set on the migrate job.
DB_APP_ROLE = os.environ.get("DB_APP_ROLE", "")

LANGUAGE_CODE = "en-gb"
# Where Eddie lives and the currency he reports in are settings, because both can
# change (a move abroad, a new home currency). Times are stored in UTC either way.
TIME_ZONE = os.environ.get("TIME_ZONE", "Europe/London")
ZoneInfo(TIME_ZONE)  # an unknown zone stops startup instead of silently becoming UTC
REPORTING_CURRENCY = os.environ.get("REPORTING_CURRENCY", "GBP")
try:
    currency_code(REPORTING_CURRENCY)
except (TypeError, ValueError) as exc:
    raise ImproperlyConfigured(f"REPORTING_CURRENCY: {exc}") from exc


def parse_reminder_day(raw: str) -> int:
    """Day of the month manual valuations are chased from. Capped at 28 so February has it."""
    try:
        day = int(raw)
    except ValueError as exc:
        raise ImproperlyConfigured(f"VALUATION_REMINDER_DAY: {raw!r} is not a number") from exc
    if not 1 <= day <= 28:
        raise ImproperlyConfigured("VALUATION_REMINDER_DAY must be between 1 and 28")
    return day


# From this day of the month, a manual account with no valuation yet gets a reminder.
VALUATION_REMINDER_DAY = parse_reminder_day(os.environ.get("VALUATION_REMINDER_DAY", "1"))


def parse_csv(name: str, raw: str) -> tuple[str, ...]:
    """A comma list with whitespace trimmed and empties dropped. An entry can't hold spaces."""
    items = tuple(part.strip() for part in raw.split(",") if part.strip())
    if any(any(ch.isspace() for ch in item) for item in items):
        raise ImproperlyConfigured(f"{name}: entries can't contain whitespace")
    return items


# Sign in with Apple: the app's bundle ids, and the Apple `sub`s allowed to sign in.
APPLE_AUDIENCES = parse_csv("APPLE_AUDIENCES", os.environ.get("APPLE_AUDIENCES", ""))
APPLE_ALLOWED_SUBS = parse_csv("APPLE_ALLOWED_SUBS", os.environ.get("APPLE_ALLOWED_SUBS", ""))

# The API authenticates by our own access token only; sessions never reach it.
REST_FRAMEWORK = {
    "DEFAULT_AUTHENTICATION_CLASSES": ["identity.authentication.AccessTokenAuthentication"],
    "DEFAULT_PERMISSION_CLASSES": ["rest_framework.permissions.IsAuthenticated"],
    "UNAUTHENTICATED_USER": None,
    # JSON only, so form bodies stay out of the schema the Swift client is built from.
    "DEFAULT_PARSER_CLASSES": ["rest_framework.parsers.JSONParser"],
    "DEFAULT_SCHEMA_CLASS": "drf_spectacular.openapi.AutoSchema",
}

SPECTACULAR_SETTINGS = {
    "TITLE": "Spending API",
    "VERSION": "1",
    "SERVE_INCLUDE_SCHEMA": False,
    # The schema view is not public: it takes the same token as every other route.
    "SERVE_PERMISSIONS": ["rest_framework.permissions.IsAuthenticated"],
    "SERVE_AUTHENTICATION": ["identity.authentication.AccessTokenAuthentication"],
    # The docs page on the admin service (spending/api_docs.py): assets from our own static
    # files, not a CDN, and no "Try it out", since the admin origin has no /api/v1.
    "SWAGGER_UI_DIST": "SIDECAR",
    "SWAGGER_UI_FAVICON_HREF": "SIDECAR",
    "SWAGGER_UI_SETTINGS": {"supportedSubmitMethods": [], "deepLinking": True},
    # The Swift client takes its type names from these, so the kinds a resolve can set get
    # a name of their own rather than the generic KindEnum. Loaded by path, at schema time.
    "ENUM_NAME_OVERRIDES": {"SettableFlowKindEnum": "ledger.services.review.SETTABLE_KINDS"},
}


def parse_large_transaction(raw: str) -> int:
    """Smallest spend, in minor units of the reporting currency, that triggers an alert."""
    try:
        minor = int(raw)
    except ValueError as exc:
        raise ImproperlyConfigured(f"LARGE_TRANSACTION_MINOR: {raw!r} is not a number") from exc
    if minor < 1:
        raise ImproperlyConfigured("LARGE_TRANSACTION_MINOR must be at least 1")
    return minor


# A new booked spend at or above this (default 250.00 in a two-decimal currency) is flagged.
LARGE_TRANSACTION_MINOR = parse_large_transaction(
    os.environ.get("LARGE_TRANSACTION_MINOR", "25000")
)

USE_I18N = True
USE_TZ = True

STATIC_URL = "static/"
STATIC_ROOT = BASE_DIR / "staticfiles"

# `LOG_FORMAT=text` is honoured only locally, so a stray variable can't break Cloud Logging.
LOG_LEVEL = os.environ.get("LOG_LEVEL", "INFO")
LOG_FORMAT: Literal["json", "text"] = (
    "text" if ENVIRONMENT == "local" and os.environ.get("LOG_FORMAT") == "text" else "json"
)
LOGGING = logging_config(LOG_LEVEL, LOG_FORMAT)

# Provider secrets: a dotted path to a SecretStore. In-memory locally and in CI.
SECRET_STORE = os.environ.get("SECRET_STORE", "connections.secrets.InMemorySecretStore")
GCP_PROJECT = os.environ.get("GOOGLE_CLOUD_PROJECT", "")

# BankSync: one workspace key shared by every BankSync Connection. The request rate
# is per workspace, so staging runs slower than prod.
BANKSYNC_SECRET_REF = os.environ.get(
    "BANKSYNC_SECRET_REF", f"projects/{GCP_PROJECT or 'local'}/secrets/banksync-api-key"
)
BANKSYNC_REQUESTS_PER_MINUTE = int(os.environ.get("BANKSYNC_REQUESTS_PER_MINUTE", "8"))

# APNs: pushes are sent only when the key id, team id and topic are all set. The .p8 key
# lives in Secret Manager under APNS_KEY_SECRET_REF.
APNS_KEY_ID = os.environ.get("APNS_KEY_ID", "")
APNS_TEAM_ID = os.environ.get("APNS_TEAM_ID", "")
APNS_TOPIC = os.environ.get("APNS_TOPIC", "")
if bool(APNS_KEY_ID) != bool(APNS_TEAM_ID):
    raise ImproperlyConfigured("APNS_KEY_ID and APNS_TEAM_ID must both be set or both be empty")
APNS_KEY_SECRET_REF = os.environ.get(
    "APNS_KEY_SECRET_REF", f"projects/{GCP_PROJECT or 'local'}/secrets/apns-key"
)


def parse_min_confidence(raw: str) -> Decimal:
    """The model's answer is applied at or above this confidence. Must be in (0, 1]."""
    try:
        value = Decimal(raw.strip())
    except InvalidOperation as exc:
        raise ImproperlyConfigured(f"CATEGORISER_MIN_CONFIDENCE: {raw!r} is not a number") from exc
    if not value.is_finite() or not Decimal(0) < value <= Decimal(1):
        raise ImproperlyConfigured("CATEGORISER_MIN_CONFIDENCE must be above 0 and at most 1")
    return value


def parse_bounded_int(name: str, raw: str, low: int, high: int | None = None) -> int:
    try:
        value = int(raw)
    except ValueError as exc:
        raise ImproperlyConfigured(f"{name}: {raw!r} is not a whole number") from exc
    if value < low or (high is not None and value > high):
        bounds = f"between {low} and {high}" if high is not None else f"at least {low}"
        raise ImproperlyConfigured(f"{name} must be {bounds}")
    return value


def parse_location(raw: str, name: str = "CATEGORISER_LOCATION") -> str:
    """A Google Cloud location. It goes into a host name or URL path, so only a plain name
    is allowed."""
    if not re.fullmatch(r"[a-z0-9]+(-[a-z0-9]+)*", raw):
        raise ImproperlyConfigured(f"{name}: {raw!r} is not a location name")
    return raw


# The model categoriser (Gemini on Vertex AI). A blank model turns it off, and every row
# no rule matches waits in the review inbox instead.
CATEGORISER_MODEL = os.environ.get("CATEGORISER_MODEL", "").strip()
CATEGORISER_LOCATION = parse_location(os.environ.get("CATEGORISER_LOCATION", "eu"))
CATEGORISER_MIN_CONFIDENCE = parse_min_confidence(
    os.environ.get("CATEGORISER_MIN_CONFIDENCE", "0.8")
)
CATEGORISER_BATCH = parse_bounded_int(
    "CATEGORISER_BATCH", os.environ.get("CATEGORISER_BATCH", "40"), 1, 100
)
CATEGORISER_MAX_CALLS = parse_bounded_int(
    "CATEGORISER_MAX_CALLS", os.environ.get("CATEGORISER_MAX_CALLS", "25"), 1
)

# The region the Cloud Run jobs live in. POST /sync starts the sync job there.
GCP_REGION = parse_location(
    os.environ.get("GOOGLE_CLOUD_REGION", "europe-west2"), "GOOGLE_CLOUD_REGION"
)

# Statement files bigger than this are refused before anything reads them.
IMPORT_MAX_BYTES = 5 * 1024 * 1024
