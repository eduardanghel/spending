import subprocess
import sys
import uuid
from datetime import timedelta
from pathlib import Path

import pytest
from django.contrib.admin.sites import site
from django.contrib.auth.models import User
from django.db import IntegrityError, transaction
from django.test import RequestFactory
from django.utils import timezone

from identity.admin import RefreshTokenAdmin
from identity.models import RefreshToken


def _token(user: User, family: uuid.UUID, token_hash: str) -> RefreshToken:
    return RefreshToken.objects.create(
        user=user,
        family=family,
        token_hash=token_hash,
        expires_at=timezone.now() + timedelta(days=30),
    )


@pytest.fixture
def user(db: None) -> User:
    return User.objects.create_user("eddie")


@pytest.mark.django_db
def test_token_hash_unique(user: User) -> None:
    _token(user, uuid.uuid4(), "a" * 64)
    with pytest.raises(IntegrityError), transaction.atomic():
        _token(user, uuid.uuid4(), "a" * 64)


@pytest.mark.django_db
def test_revoke_family_action_revokes_whole_family_only(user: User) -> None:
    fam, other = uuid.uuid4(), uuid.uuid4()
    first = _token(user, fam, "1" * 64)
    _token(user, fam, "2" * 64)
    untouched = _token(user, other, "3" * 64)
    already = _token(user, fam, "4" * 64)
    stamp = timezone.now() - timedelta(days=1)
    RefreshToken.objects.filter(pk=already.pk).update(revoked_at=stamp)

    model_admin = RefreshTokenAdmin(RefreshToken, site)
    request = RequestFactory().post("/")
    request._messages = type("M", (), {"add": lambda *a, **k: None})()  # type: ignore[attr-defined]
    model_admin.revoke_family(request, RefreshToken.objects.filter(pk=first.pk))

    assert RefreshToken.objects.filter(family=fam, revoked_at__isnull=True).count() == 0
    already.refresh_from_db()
    assert already.revoked_at == stamp
    untouched.refresh_from_db()
    assert untouched.revoked_at is None


@pytest.mark.django_db
def test_admin_is_read_only_and_hides_hash(user: User) -> None:
    model_admin = RefreshTokenAdmin(RefreshToken, site)
    request = RequestFactory().get("/")
    assert not model_admin.has_add_permission(request)
    assert not model_admin.has_change_permission(request)
    assert not model_admin.has_delete_permission(request)
    assert "token_hash" not in model_admin.list_display


def test_lint_imports_contracts() -> None:
    result = subprocess.run(
        [str(Path(sys.executable).with_name("lint-imports"))], capture_output=True, text=True
    )
    assert result.returncode == 0, result.stdout + result.stderr
