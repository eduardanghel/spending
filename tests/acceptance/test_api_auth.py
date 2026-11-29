"""API sign-in on the deployed stack: forged Apple tokens, minted tokens, and the admin service."""

import hashlib
import time
import uuid

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa
from django.db.backends.base.base import BaseDatabaseWrapper

from tests.acceptance.conftest import Fetch, Response, require_env

# Must match `apple_audiences` in infra/envs/staging.tfvars. With it set, the verifier gets past
# its "not configured" check, so the 401 below comes from checking the signature against
# Apple's real key set (the forged `kid` is not one of Apple's).
STAGING_APPLE_AUDIENCE = "com.example.acceptance"


def forged_apple_token() -> str:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    now = int(time.time())
    claims = {
        "iss": "https://appleid.apple.com",
        "aud": STAGING_APPLE_AUDIENCE,
        "sub": f"000000.{uuid.uuid4().hex}.0000",
        "iat": now,
        "exp": now + 600,
        "nonce": hashlib.sha256(b"acceptance-nonce").hexdigest(),
    }
    return jwt.encode(claims, key, algorithm="RS256", headers={"kid": "forged"})


def test_forged_apple_token_refused(fetch: Fetch) -> None:
    resp = fetch(
        "/api/v1/auth/apple",
        json_body={"identity_token": forged_apple_token(), "nonce": "acceptance-nonce"},
    )
    assert resp.status == 401, f"a forged Apple token got {resp.status}, expected 401"


def test_minted_token_reaches_me_and_reuse_revokes(
    fetch: Fetch, db_connection: BaseDatabaseWrapper
) -> None:
    from django.contrib.auth import get_user_model

    from identity.models import RefreshToken
    from identity.services import issue_tokens

    username = f"acceptance-{uuid.uuid4().hex[:12]}"
    user = get_user_model().objects.create_user(username, password=None)
    try:
        pair = issue_tokens(user)
        me = fetch("/api/v1/auth/me", headers={"Authorization": f"Bearer {pair.access}"})
        assert me.status == 200, f"/auth/me with a minted token got {me.status}"
        assert me.body == {"user": user.id}, "/auth/me returned another user"

        first = fetch("/api/v1/auth/refresh", json_body={"refresh": pair.refresh})
        assert first.status == 200, f"the first refresh got {first.status}"
        new_refresh = first.body["refresh"]

        reuse = fetch("/api/v1/auth/refresh", json_body={"refresh": pair.refresh})
        assert reuse.status == 401, f"reusing a refresh token got {reuse.status}, expected 401"

        tokens = list(RefreshToken.objects.filter(user=user))
        assert len(tokens) >= 2, f"expected the family's tokens, found {len(tokens)}"
        unrevoked = [t.id for t in tokens if t.revoked_at is None]
        assert not unrevoked, f"reuse left refresh tokens unrevoked: {unrevoked}"

        after = fetch("/api/v1/auth/refresh", json_body={"refresh": new_refresh})
        assert after.status == 401, f"the revoked family's new token got {after.status}"
    finally:
        user.delete()


def assert_admin_refused_api(resp: Response) -> None:
    """The live leg: nobody without IAP access reaches /api/v1 on the admin service.

    IAP answers unauthenticated requests itself, so its refusal says nothing about Django's
    routes; `assert_role_has_no_api` covers those. If the request did reach Django, only a
    404 shows the API isn't mounted (a 401 would be the API's own auth answering).
    """
    headers = {k.lower(): v for k, v in resp.headers.items()}
    if headers.get("x-goog-iap-generated-response"):
        assert resp.status in (302, 401, 403), f"IAP answered /api/v1 with {resp.status}"
    else:
        assert resp.status == 404, (
            f"the admin service itself answered /api/v1 with {resp.status}, expected 404"
        )


def assert_role_has_no_api(role: str) -> None:
    """The routing leg: this image, run with the admin service's role, has no /api/v1."""
    from django.urls import Resolver404, URLResolver
    from django.urls.resolvers import RegexPattern

    import spending.urls

    assert role == "admin", f"the admin service runs with SERVICE_ROLE={role!r}, not 'admin'"
    patterns = spending.urls.build_urlpatterns(role, iap_audience="acceptance")
    resolver = URLResolver(RegexPattern(r"^/"), patterns)
    resolver.resolve("/admin/")  # proves the resolver sees the admin's real routes
    try:
        match = resolver.resolve("/api/v1/auth/me")
    except Resolver404:
        return
    raise AssertionError(f"the admin's routes serve /api/v1/auth/me ({match.view_name})")


def test_admin_service_has_no_api(fetch: Fetch, admin_url: str, django_settings: None) -> None:
    # The acceptance job can't pass IAP (giving it access would widen who reaches the admin),
    # so check both what IAP lets through and what Django would route behind it.
    assert_admin_refused_api(fetch(f"{admin_url}/api/v1/auth/me", follow_redirects=False))
    assert_role_has_no_api(require_env("ADMIN_SERVICE_ROLE"))
