"""Our own API tokens: a short access JWT and a rotating refresh token in a family."""

import hashlib
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import patch

import jwt
import pytest
from django.conf import settings
from django.contrib.auth.models import User
from django.db import connection
from django.test import override_settings

from identity import services
from identity.models import RefreshToken
from identity.services import ACCESS_TTL, REFRESH_TTL, TokenRefused
from tests.factories import UserFactory

NOW = datetime(2026, 5, 1, 12, 0, tzinfo=UTC)


@pytest.fixture
def user(db: None) -> User:
    return UserFactory.create(username="apple:someone")


def _row(token: str) -> RefreshToken:
    return RefreshToken.objects.get(token_hash=hashlib.sha256(token.encode()).hexdigest())


def _refused(call: object, *args: object, **kwargs: object) -> str:
    with pytest.raises(TokenRefused) as info:
        call(*args, **kwargs)  # type: ignore[operator]
    return info.value.code


def test_ttls() -> None:
    assert timedelta(minutes=15) == ACCESS_TTL
    assert timedelta(days=30) == REFRESH_TTL


def test_access_token_round_trips(user: User) -> None:
    pair = services.issue_tokens(user, now=NOW)
    assert services.decode_access(pair.access, now=NOW) == user.id
    assert pair.access_expires_in == 900


def test_access_token_expires_after_15_minutes(user: User) -> None:
    pair = services.issue_tokens(user, now=NOW)
    just_before = NOW + timedelta(minutes=14, seconds=59)
    assert services.decode_access(pair.access, now=just_before) == user.id
    at_expiry = NOW + timedelta(minutes=15)
    assert _refused(services.decode_access, pair.access, now=at_expiry) == "expired"


def test_access_token_claims(user: User) -> None:
    pair = services.issue_tokens(user, now=NOW)
    claims = jwt.decode(pair.access, options={"verify_signature": False})
    assert claims["sub"] == str(user.id)
    assert claims["typ"] == "access"
    assert claims["iss"] == "spending"
    assert claims["aud"] == "api"
    assert claims["exp"] - claims["iat"] == 900


@override_settings(SECRET_KEY="synthetic-secret-key-for-tests-only-0123456789abcdef")  # noqa: S106
def test_access_key_is_derived_not_secret_key(user: User) -> None:
    claims = {
        "sub": str(user.id),
        "typ": "access",
        "iss": "spending",
        "aud": "api",
        "iat": int(NOW.timestamp()),
        "exp": int((NOW + timedelta(minutes=15)).timestamp()),
    }
    forged = jwt.encode(claims, settings.SECRET_KEY, algorithm="HS256")
    assert _refused(services.decode_access, forged, now=NOW) == "bad_signature"


@pytest.mark.parametrize(
    ("override", "code"),
    [
        ({"typ": "refresh"}, "bad_token"),
        ({"iss": "someone-else"}, "bad_token"),
        ({"aud": "admin"}, "bad_token"),
        ({"sub": None}, "bad_token"),
        ({"sub": "abc"}, "bad_token"),
    ],
)
def test_access_token_with_wrong_claims_refused(
    user: User, override: dict[str, object], code: str
) -> None:
    claims: dict[str, object] = {
        "sub": str(user.id),
        "typ": "access",
        "iss": "spending",
        "aud": "api",
        "iat": int(NOW.timestamp()),
        "exp": int((NOW + timedelta(minutes=15)).timestamp()),
    }
    claims.update(override)
    claims = {k: v for k, v in claims.items() if v is not None}
    token = jwt.encode(claims, services.access_key(), algorithm="HS256")
    assert _refused(services.decode_access, token, now=NOW) == code


def test_access_token_with_other_algorithm_refused(user: User) -> None:
    claims = {
        "sub": str(user.id),
        "typ": "access",
        "iss": "spending",
        "aud": "api",
        "iat": int(NOW.timestamp()),
        "exp": int((NOW + timedelta(minutes=15)).timestamp()),
    }
    token = jwt.encode(claims, "", algorithm="none")
    assert _refused(services.decode_access, token, now=NOW) == "bad_token"


@pytest.mark.parametrize("token", ["", "abc", "a.b.c", "\ud800", "t\u00e9.x.y"])
def test_garbage_access_token_refused(token: str) -> None:
    assert _refused(services.decode_access, token, now=NOW) == "bad_token"


def test_refresh_token_stored_only_as_hash(user: User) -> None:
    pair = services.issue_tokens(user, now=NOW)
    row = _row(pair.refresh)
    assert pair.refresh not in row.token_hash
    assert row.expires_at == NOW + REFRESH_TTL
    assert row.used_at is None and row.revoked_at is None


def test_refresh_rotates(user: User) -> None:
    first = services.issue_tokens(user, now=NOW)
    second = services.refresh(first.refresh, now=NOW + timedelta(minutes=1))
    assert second.refresh != first.refresh
    assert services.decode_access(second.access, now=NOW + timedelta(minutes=1)) == user.id
    old, new = _row(first.refresh), _row(second.refresh)
    assert old.used_at == NOW + timedelta(minutes=1)
    assert new.family == old.family
    assert new.used_at is None and new.revoked_at is None
    third = services.refresh(second.refresh, now=NOW + timedelta(minutes=2))
    assert _row(third.refresh).family == old.family


def test_reused_refresh_revokes_family(user: User) -> None:
    first = services.issue_tokens(user, now=NOW)
    second = services.refresh(first.refresh, now=NOW)
    other_family = services.issue_tokens(user, now=NOW)

    assert _refused(services.refresh, first.refresh, now=NOW) == "reused"

    # The revocation committed although the call refused: the newest token is dead too.
    assert _row(second.refresh).revoked_at is not None
    assert _refused(services.refresh, second.refresh, now=NOW) == "revoked"
    # Another family (another device) is untouched.
    assert _row(other_family.refresh).revoked_at is None
    services.refresh(other_family.refresh, now=NOW)


@pytest.mark.django_db(transaction=True)
def test_reuse_revocation_survives_without_test_transaction() -> None:
    # The test above runs inside a transaction the test owns; this one proves the
    # revocation really commits when the service owns the transaction.
    user = UserFactory.create(username="apple:committed")
    first = services.issue_tokens(user, now=NOW)
    second = services.refresh(first.refresh, now=NOW)
    assert _refused(services.refresh, first.refresh, now=NOW) == "reused"
    assert _row(second.refresh).revoked_at is not None


def test_expired_refresh_refused(user: User) -> None:
    pair = services.issue_tokens(user, now=NOW)
    assert _refused(services.refresh, pair.refresh, now=NOW + REFRESH_TTL) == "expired"
    assert _row(pair.refresh).used_at is None


def test_unknown_refresh_refused(db: None) -> None:
    assert _refused(services.refresh, "not-a-token", now=NOW) == "unknown"


def test_inactive_user_refresh_refused(user: User) -> None:
    pair = services.issue_tokens(user, now=NOW)
    user.is_active = False
    user.save()
    assert _refused(services.refresh, pair.refresh, now=NOW) == "inactive"


def test_logout_revokes(user: User) -> None:
    first = services.issue_tokens(user, now=NOW)
    second = services.refresh(first.refresh, now=NOW)
    services.logout(second.refresh)
    assert _refused(services.refresh, second.refresh, now=NOW) == "revoked"
    family = _row(first.refresh).family
    assert not RefreshToken.objects.filter(family=family, revoked_at=None).exists()


def test_logout_unknown_token_is_a_no_op(db: None) -> None:
    services.logout("not-a-token")


def _wait_for_lock_waiter(timeout: float = 10.0) -> None:
    """Block until some backend is waiting on a lock, so the race is set up, not hoped for."""
    deadline = time.monotonic() + timeout
    with connection.cursor() as cursor:
        while time.monotonic() < deadline:
            cursor.execute(
                "select count(*) from pg_locks where locktype = 'advisory' and not granted"
            )
            row = cursor.fetchone()
            if row is not None and row[0] > 0:
                return
            time.sleep(0.01)
    raise AssertionError("the second call never waited on a lock")


def _concurrent_with_rotation(
    token: str, action: Callable[[], object]
) -> tuple[str, list[BaseException]]:
    """Hold a rotation of `token` open after it has written its new token, run `action`
    in another thread until it waits on a lock, then let the rotation commit.

    Returns the rotated-in token and any errors the threads raised."""
    written, release = threading.Event(), threading.Event()
    rotated: list[str] = []
    errors: list[BaseException] = []
    real_issue = services.issue_tokens

    def held_issue(*args: Any, **kwargs: Any) -> services.TokenPair:
        pair = real_issue(*args, **kwargs)
        rotated.append(pair.refresh)
        written.set()
        assert release.wait(10)
        return pair

    def run(fn: Callable[[], object]) -> None:
        try:
            fn()
        except BaseException as exc:
            errors.append(exc)
        finally:
            connection.close()

    with patch.object(services, "issue_tokens", held_issue):
        rotator = threading.Thread(target=run, args=(lambda: services.refresh(token, now=NOW),))
        rotator.start()
        try:
            assert written.wait(10)
        except BaseException:
            release.set()
            raise
        other = threading.Thread(target=run, args=(action,))
        other.start()
        try:
            _wait_for_lock_waiter()
        finally:
            release.set()
        rotator.join(10)
        other.join(10)
    assert not rotator.is_alive() and not other.is_alive()
    return rotated[0], errors


@pytest.mark.django_db(transaction=True)
def test_replay_during_rotation_revokes_the_token_it_rotates_in() -> None:
    # The thief rotates B -> C while the victim replays the spent A. The replay must wait
    # for the rotation to commit and then revoke C too, or the thief keeps a live token.
    user = UserFactory.create(username="apple:raced")
    a = services.issue_tokens(user, now=NOW)
    b = services.refresh(a.refresh, now=NOW)

    def replay() -> None:
        with pytest.raises(TokenRefused):
            services.refresh(a.refresh, now=NOW)

    c, errors = _concurrent_with_rotation(b.refresh, replay)
    assert errors == []
    assert _row(c).revoked_at is not None
    assert _refused(services.refresh, c, now=NOW) == "revoked"


@pytest.mark.django_db(transaction=True)
def test_logout_during_rotation_revokes_the_token_it_rotates_in() -> None:
    user = UserFactory.create(username="apple:raced-logout")
    a = services.issue_tokens(user, now=NOW)

    c, errors = _concurrent_with_rotation(a.refresh, lambda: services.logout(a.refresh))
    assert errors == []
    assert _row(c).revoked_at is not None
