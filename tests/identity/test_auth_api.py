"""The auth endpoints under /api/v1/auth, on the api role's urlconf."""

import hashlib
import logging
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import patch

import jwt
import pytest
from django.contrib.auth.models import User
from django.test import Client, override_settings

from identity import services
from identity.domain.apple import AppleClaims, SignInRefused
from identity.models import RefreshToken
from tests.factories import UserFactory
from tests.identity.test_apple import _KEY, AUD, NONCE, SUB, _Key

pytestmark = [pytest.mark.django_db, pytest.mark.urls("tests.urlconfs.api")]

CODES = [
    "bad_token",
    "bad_signature",
    "bad_issuer",
    "bad_audience",
    "expired",
    "bad_nonce",
    "not_allowed",
    "not_configured",
]


def _post(client: Client, path: str, body: Any) -> Any:
    return client.post(f"/api/v1/auth/{path}", body, content_type="application/json")


def _sign_in(client: Client) -> Any:
    with patch("identity.services.verify_apple_token", return_value=AppleClaims(sub=SUB)):
        return _post(client, "apple", {"identity_token": "tok", "nonce": NONCE})


def _real_apple_token() -> str:
    now = datetime.now(UTC)
    return jwt.encode(
        {
            "iss": "https://appleid.apple.com",
            "aud": AUD,
            "sub": SUB,
            "iat": now - timedelta(minutes=1),
            "exp": now + timedelta(minutes=10),
            "nonce": hashlib.sha256(NONCE.encode()).hexdigest(),
        },
        _KEY,
        algorithm="RS256",
        headers={"kid": "k1"},
    )


def test_apple_sign_in_end_to_end_with_real_verifier(client: Client, settings: Any) -> None:
    from identity import apple

    settings.APPLE_AUDIENCES = (AUD,)
    settings.APPLE_ALLOWED_SUBS = (SUB,)
    jwks = type("Jwks", (), {"get_signing_key_from_jwt": lambda self, t: _Key(_KEY.public_key())})()
    with patch.object(apple, "jwk_client", return_value=jwks):
        response = _post(client, "apple", {"identity_token": _real_apple_token(), "nonce": NONCE})
    assert response.status_code == 200
    body = response.json()
    assert set(body) == {"access", "refresh", "access_expires_in"}
    assert body["access_expires_in"] == 900
    user = User.objects.get(username=f"apple:{SUB}")
    assert not user.is_staff and not user.is_superuser
    assert not user.has_usable_password()
    me = client.get("/api/v1/auth/me", HTTP_AUTHORIZATION=f"Bearer {body['access']}")
    assert me.status_code == 200
    assert me.json() == {"user": user.id}


def test_apple_sign_in_reuses_user_and_starts_new_family(client: Client) -> None:
    first = _sign_in(client).json()
    second = _sign_in(client).json()
    assert User.objects.filter(username=f"apple:{SUB}").count() == 1
    families = {
        RefreshToken.objects.get(token_hash=hashlib.sha256(t.encode()).hexdigest()).family
        for t in (first["refresh"], second["refresh"])
    }
    assert len(families) == 2


@pytest.mark.parametrize("code", CODES)
def test_apple_endpoint_401_generic_body(client: Client, code: str) -> None:
    with patch("identity.services.verify_apple_token", side_effect=SignInRefused(code)):
        response = _post(client, "apple", {"identity_token": "tok", "nonce": NONCE})
    assert response.status_code == 401
    assert response.json() == {"detail": "sign-in refused"}
    assert not User.objects.filter(username__startswith="apple:").exists()


@pytest.mark.parametrize(
    "body",
    [{}, {"identity_token": "tok"}, {"nonce": "n"}, {"identity_token": 1, "nonce": "n"}, []],
)
def test_apple_endpoint_malformed_body_401_generic(client: Client, body: Any) -> None:
    response = _post(client, "apple", body)
    assert response.status_code == 401
    assert response.json() == {"detail": "sign-in refused"}


@pytest.mark.parametrize(
    "raw",
    [
        '{"identity_token": "\\ud800", "nonce": "x"}',
        '{"identity_token": "tok", "nonce": "\\ud800"}',
        '{"identity_token": "t\\u00e9", "nonce": "x"}',
    ],
)
def test_apple_endpoint_lone_surrogate_or_non_ascii_401(client: Client, raw: str) -> None:
    response = client.post("/api/v1/auth/apple", raw, content_type="application/json")
    assert response.status_code == 401
    assert response.json() == {"detail": "sign-in refused"}


def test_apple_endpoint_rejects_get(client: Client) -> None:
    assert client.get("/api/v1/auth/apple").status_code == 405


def test_refresh_endpoint_rotates(client: Client) -> None:
    first = _sign_in(client).json()
    response = _post(client, "refresh", {"refresh": first["refresh"]})
    assert response.status_code == 200
    second = response.json()
    assert set(second) == {"access", "refresh", "access_expires_in"}
    assert second["refresh"] != first["refresh"]


@pytest.mark.parametrize("body", [{}, {"refresh": "nope"}, {"refresh": 5}, []])
def test_refresh_endpoint_401_generic(client: Client, body: Any) -> None:
    response = _post(client, "refresh", body)
    assert response.status_code == 401
    assert response.json() == {"detail": "token refused"}


@pytest.mark.parametrize("raw", ['{"refresh": "\\ud800"}', '{"refresh": "t\\u00e9"}'])
def test_refresh_endpoint_lone_surrogate_or_non_ascii_401(client: Client, raw: str) -> None:
    response = client.post("/api/v1/auth/refresh", raw, content_type="application/json")
    assert response.status_code == 401
    assert response.json() == {"detail": "token refused"}


def test_refresh_endpoint_reuse_revokes_family(client: Client) -> None:
    first = _sign_in(client).json()
    second = _post(client, "refresh", {"refresh": first["refresh"]}).json()
    reused = _post(client, "refresh", {"refresh": first["refresh"]})
    assert reused.status_code == 401
    assert reused.json() == {"detail": "token refused"}
    assert _post(client, "refresh", {"refresh": second["refresh"]}).status_code == 401


def test_logout_endpoint(client: Client) -> None:
    pair = _sign_in(client).json()
    assert _post(client, "logout", {"refresh": pair["refresh"]}).status_code == 204
    assert _post(client, "refresh", {"refresh": pair["refresh"]}).status_code == 401


@pytest.mark.parametrize("body", [{"refresh": "unknown"}, {}, {"refresh": 3}])
def test_logout_unknown_or_malformed_still_204(client: Client, body: Any) -> None:
    assert _post(client, "logout", body).status_code == 204


@pytest.mark.parametrize("raw", ['{"refresh": "\\ud800"}', '{"refresh": "t\\u00e9"}'])
def test_logout_lone_surrogate_or_non_ascii_still_204(client: Client, raw: str) -> None:
    response = client.post("/api/v1/auth/logout", raw, content_type="application/json")
    assert response.status_code == 204


def test_me_non_ascii_bearer_401(client: Client) -> None:
    response = client.get("/api/v1/auth/me", HTTP_AUTHORIZATION="Bearer t\u00e9.x.y")
    assert response.status_code == 401


def test_me_requires_token(client: Client) -> None:
    response = client.get("/api/v1/auth/me")
    assert response.status_code == 401
    assert response["WWW-Authenticate"] == "Bearer"
    for header in ["Bearer nonsense", "Bearer ", "Basic abc", "Bearer a b"]:
        bad = client.get("/api/v1/auth/me", HTTP_AUTHORIZATION=header)
        assert bad.status_code == 401, header


def test_me_refuses_expired_token(client: Client) -> None:
    user = UserFactory.create(username="apple:old")
    old = services.issue_tokens(user, now=datetime.now(UTC) - timedelta(minutes=16))
    response = client.get("/api/v1/auth/me", HTTP_AUTHORIZATION=f"Bearer {old.access}")
    assert response.status_code == 401


def test_me_refuses_inactive_or_deleted_user(client: Client) -> None:
    user = UserFactory.create(username="apple:gone")
    pair = services.issue_tokens(user)
    user.is_active = False
    user.save()
    bearer = f"Bearer {pair.access}"
    assert client.get("/api/v1/auth/me", HTTP_AUTHORIZATION=bearer).status_code == 401
    user.delete()
    assert client.get("/api/v1/auth/me", HTTP_AUTHORIZATION=bearer).status_code == 401


def test_session_login_does_not_authenticate_api(client: Client) -> None:
    admin = UserFactory.create(username="admin", is_staff=True, is_superuser=True)
    client.force_login(admin)
    assert client.get("/api/v1/auth/me").status_code == 401


def test_logs_never_contain_token(client: Client, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    apple_token = _real_apple_token()
    secrets: list[str] = [apple_token, SUB, f"apple:{SUB}"]

    first = _sign_in(client).json()
    with patch("identity.services.verify_apple_token", side_effect=SignInRefused("not_allowed")):
        _post(client, "apple", {"identity_token": apple_token, "nonce": NONCE})
    second = _post(client, "refresh", {"refresh": first["refresh"]}).json()
    _post(client, "refresh", {"refresh": first["refresh"]})  # reuse
    third = _sign_in(client).json()
    _post(client, "logout", {"refresh": third["refresh"]})
    client.get("/api/v1/auth/me", HTTP_AUTHORIZATION=f"Bearer {third['access']}")
    client.get("/api/v1/auth/me", HTTP_AUTHORIZATION="Bearer garbage-token")
    secrets += [
        first["access"],
        first["refresh"],
        second["access"],
        second["refresh"],
        third["access"],
        third["refresh"],
        "garbage-token",
    ]

    from identity import apple

    jwks = type("Jwks", (), {"get_signing_key_from_jwt": lambda self, t: _Key(_KEY.public_key())})()
    with (
        override_settings(APPLE_AUDIENCES=(AUD,), APPLE_ALLOWED_SUBS=(SUB,)),
        patch.object(apple, "jwk_client", return_value=jwks),
    ):
        real = _post(client, "apple", {"identity_token": apple_token, "nonce": NONCE})
    assert real.status_code == 200
    secrets += [real.json()["access"], real.json()["refresh"]]

    assert caplog.records, "expected the outcome lines"
    for record in caplog.records:
        texts = [record.getMessage(), repr(record.args)]
        texts += [repr(v) for v in record.__dict__.values()]
        blob = " ".join(texts)
        for secret in secrets:
            assert secret not in blob, record.__dict__
    messages = [r.getMessage() for r in caplog.records]
    assert any("apple sign-in" in m and "ok" in m for m in messages)
    assert any("apple sign-in" in m and "not_allowed" in m for m in messages)
    assert any("token refresh" in m and "reused" in m for m in messages)
