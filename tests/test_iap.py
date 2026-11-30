import logging
import time
from collections.abc import Iterator, Mapping
from typing import Any
from unittest.mock import patch

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from django.contrib.auth import get_user_model
from django.test import Client, override_settings
from google.auth import crypt, jwt

from spending.iap import IAP_ISSUER, IapError, verify_iap_jwt

AUD = "/projects/123/locations/europe-west2/services/admin"
KID = "test-key"
EMAIL = "eddie@example.com"


def hdr(token: str) -> dict[str, str]:
    return {"X-Goog-IAP-JWT-Assertion": token}


def _keypair() -> tuple[crypt.Signer, str]:
    key = ec.generate_private_key(ec.SECP256R1())
    private_pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    public_pem = (
        key.public_key()
        .public_bytes(
            serialization.Encoding.PEM,
            serialization.PublicFormat.SubjectPublicKeyInfo,
        )
        .decode()
    )
    return crypt.es256.ES256Signer.from_string(private_pem, KID), public_pem


SIGNER, PUBLIC_PEM = _keypair()
CERTS: Mapping[str, str] = {KID: PUBLIC_PEM}


def make_token(
    *,
    signer: Any = None,
    email: str = EMAIL,
    aud: str = AUD,
    iss: str = IAP_ISSUER,
    exp_offset: int = 600,
    iat_offset: int = 0,
) -> str:
    now = int(time.time())
    claims = {
        "email": email,
        "aud": aud,
        "iss": iss,
        "iat": now + iat_offset,
        "exp": now + exp_offset,
    }
    token: bytes = jwt.encode(signer or SIGNER, claims, header={"kid": KID})
    return token.decode()


def test_valid_token_returns_email() -> None:
    assert verify_iap_jwt(make_token(email="Eddie@Example.com"), AUD, CERTS) == EMAIL


def test_expired_token_rejected() -> None:
    with pytest.raises(IapError):
        verify_iap_jwt(make_token(exp_offset=-3600), AUD, CERTS)


def test_small_clock_skew_accepted_but_large_rejected() -> None:
    assert verify_iap_jwt(make_token(iat_offset=10), AUD, CERTS) == EMAIL
    with pytest.raises(IapError):
        verify_iap_jwt(make_token(iat_offset=120), AUD, CERTS)


def test_wrong_audience_rejected() -> None:
    with pytest.raises(IapError):
        verify_iap_jwt(make_token(aud="/projects/999/global/backendServices/1"), AUD, CERTS)


def test_wrong_issuer_rejected() -> None:
    with pytest.raises(IapError):
        verify_iap_jwt(make_token(iss="https://accounts.google.com"), AUD, CERTS)


def test_token_signed_by_other_key_rejected() -> None:
    other, _ = _keypair()
    with pytest.raises(IapError):
        verify_iap_jwt(make_token(signer=other), AUD, CERTS)


def test_garbage_token_rejected() -> None:
    with pytest.raises(IapError):
        verify_iap_jwt("not-a-jwt", AUD, CERTS)


def test_missing_email_rejected() -> None:
    with pytest.raises(IapError):
        verify_iap_jwt(make_token(email=""), AUD, CERTS)


MIDDLEWARE = [
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "spending.iap.IapAuthMiddleware",
]


@pytest.fixture
def iap_client() -> Iterator[Client]:
    with (
        override_settings(
            MIDDLEWARE=MIDDLEWARE,
            IAP_AUDIENCE=AUD,
            ADMIN_EMAILS=[EMAIL],
            ROOT_URLCONF="tests.urlconfs.admin_iap",
        ),
        patch("spending.iap.fetch_certs", return_value=CERTS),
    ):
        client = Client()
        yield client


def test_no_assertion_header_is_403(iap_client: Client) -> None:
    assert iap_client.get("/admin/").status_code == 403


@pytest.mark.django_db
def test_forged_email_header_without_jwt_is_403(iap_client: Client) -> None:
    response = iap_client.get(
        "/admin/",
        HTTP_X_GOOG_AUTHENTICATED_USER_EMAIL=f"accounts.google.com:{EMAIL}",
    )
    assert response.status_code == 403
    assert not get_user_model().objects.filter(username=EMAIL).exists()


def test_forged_jwt_is_403(iap_client: Client) -> None:
    other, _ = _keypair()
    assert iap_client.get("/admin/", headers=hdr(make_token(signer=other))).status_code == 403


@pytest.mark.django_db
def test_unlisted_email_is_403(iap_client: Client) -> None:
    token = make_token(email="stranger@example.com")
    assert iap_client.get("/admin/", headers=hdr(token)).status_code == 403
    assert not get_user_model().objects.filter(username="stranger@example.com").exists()


@pytest.mark.django_db
def test_listed_email_becomes_superuser_and_sees_admin_index(iap_client: Client) -> None:
    response = iap_client.get("/admin/", headers=hdr(make_token()))
    assert response.status_code == 200
    assert "Site administration" in response.content.decode()
    user = get_user_model().objects.get(username=EMAIL)
    assert user.is_staff
    assert user.is_superuser
    assert user.email == EMAIL
    assert not user.has_usable_password()


@pytest.mark.django_db
def test_second_request_reuses_session(iap_client: Client) -> None:
    token = make_token()
    iap_client.get("/admin/", headers=hdr(token))
    session_key = iap_client.session.session_key
    assert iap_client.get("/admin/", headers=hdr(token)).status_code == 200
    assert iap_client.session.session_key == session_key


@pytest.mark.django_db
def test_user_removed_from_allowlist_is_locked_out_despite_session(iap_client: Client) -> None:
    token = make_token()
    assert iap_client.get("/admin/", headers=hdr(token)).status_code == 200
    with override_settings(ADMIN_EMAILS=[]):
        assert iap_client.get("/admin/", headers=hdr(token)).status_code == 403


@pytest.mark.django_db
def test_different_identity_replaces_session_user(iap_client: Client) -> None:
    iap_client.get("/admin/", headers=hdr(make_token()))
    with override_settings(ADMIN_EMAILS=[EMAIL, "other@example.com"]):
        response = iap_client.get("/admin/", headers=hdr(make_token(email="other@example.com")))
    assert response.status_code == 200
    assert iap_client.session["_auth_user_id"] == str(
        get_user_model().objects.get(username="other@example.com").pk
    )


@pytest.mark.django_db
def test_admin_login_redirects_when_iap_configured(iap_client: Client) -> None:
    response = iap_client.get("/admin/login/", headers=hdr(make_token()))
    assert response.status_code == 302
    assert response["Location"] == "/admin/"


def test_rejected_token_log_has_no_token(
    iap_client: Client, caplog: pytest.LogCaptureFixture
) -> None:
    token = make_token(iss="https://accounts.google.com")
    with caplog.at_level(logging.WARNING, logger="spending.iap"):
        assert iap_client.get("/admin/", headers=hdr(token)).status_code == 403
    records = [r for r in caplog.records if r.name == "spending.iap"]
    assert records
    assert records[0].levelno == logging.WARNING
    rendered = " ".join(f"{r.getMessage()} {getattr(r, 'fields', '')}" for r in records)
    assert token not in rendered
    assert token.split(".")[1] not in rendered
    assert AUD in rendered


def test_garbage_token_logs_unknown_aud(
    iap_client: Client, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING, logger="spending.iap"):
        assert iap_client.get("/admin/", headers=hdr("garbage")).status_code == 403
    assert any(r.levelno == logging.WARNING for r in caplog.records)


def test_certs_fetch_failure_is_403(iap_client: Client) -> None:
    with patch("spending.iap.fetch_certs", side_effect=OSError("boom")):
        assert iap_client.get("/admin/", headers=hdr(make_token())).status_code == 403


@pytest.mark.django_db
def test_health_and_ready_open_but_admin_still_closed(iap_client: Client) -> None:
    assert iap_client.get("/health").status_code == 200
    assert iap_client.get("/ready").status_code == 200
    assert iap_client.get("/admin/").status_code == 403


@pytest.mark.parametrize("suffix", [".x", ".e30", ".!!!"])
def test_malformed_token_log_has_no_token_segments(
    iap_client: Client, caplog: pytest.LogCaptureFixture, suffix: str
) -> None:
    valid = make_token()
    token = valid + suffix
    with caplog.at_level(logging.DEBUG):
        assert iap_client.get("/admin/", headers=hdr(token)).status_code == 403
    for record in caplog.records:
        rendered = f"{record.getMessage()} {record.args} {getattr(record, 'fields', '')}"
        rendered += f" {record.exc_text or ''} {record.exc_info}"
        for segment in valid.split("."):
            assert segment not in rendered


def test_verify_error_text_has_no_token() -> None:
    valid = make_token()
    with pytest.raises(IapError) as info:
        verify_iap_jwt(valid + ".x", AUD, CERTS)
    assert all(segment not in str(info.value) for segment in valid.split("."))


ADMIN_HOSTS = ["admin-123.europe-west2.run.app", "admin-abc123-nw.a.run.app"]


@pytest.fixture
def pinned_admin() -> Iterator[Client]:
    # The deployed admin's whole middleware stack, with its hosts pinned the way Terraform
    # pins them.
    from django.conf import settings

    middleware = list(settings.MIDDLEWARE)
    if "spending.iap.IapAuthMiddleware" not in middleware:
        auth = middleware.index("django.contrib.auth.middleware.AuthenticationMiddleware")
        middleware.insert(auth + 1, "spending.iap.IapAuthMiddleware")
    with (
        override_settings(
            MIDDLEWARE=middleware,
            IAP_AUDIENCE=AUD,
            ADMIN_EMAILS=[EMAIL],
            ROOT_URLCONF="tests.urlconfs.admin_iap",
            ALLOWED_HOSTS=ADMIN_HOSTS,
        ),
        patch("spending.iap.fetch_certs", return_value=CERTS),
    ):
        yield Client()


@pytest.mark.django_db
@pytest.mark.parametrize("path", ["/admin/", "/admin/login/", "/static/admin/css/base.css"])
@pytest.mark.parametrize("host", ["forged.example", "admin-123.europe-west2.run.app.evil"])
def test_admin_with_a_forged_host_never_serves_a_page(
    pinned_admin: Client, path: str, host: str
) -> None:
    # Even with a valid IAP assertion, a Host the admin doesn't own gets a 400 or 404.
    response = pinned_admin.get(path, headers=hdr(make_token()), HTTP_HOST=host)
    assert response.status_code in (400, 404)


@pytest.mark.django_db
@pytest.mark.parametrize("host", ADMIN_HOSTS)
def test_admin_answers_on_each_of_its_own_hosts(pinned_admin: Client, host: str) -> None:
    response = pinned_admin.get("/admin/", headers=hdr(make_token()), HTTP_HOST=host)
    assert response.status_code == 200
    assert "Site administration" in response.content.decode()
