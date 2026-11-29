"""Shared API test client. Every JSON response it fetches is checked for floats, because
money on the wire is integer minor units."""

import json
from typing import Any

import pytest
from django.contrib.auth.models import User
from rest_framework.test import APIClient

from identity.services import issue_tokens


def assert_no_float(obj: Any, path: str = "$") -> None:
    if isinstance(obj, float):
        raise AssertionError(f"float at {path}: {obj!r}")
    if isinstance(obj, dict):
        for key, value in obj.items():
            assert_no_float(value, f"{path}.{key}")
    elif isinstance(obj, list | tuple):
        for i, value in enumerate(obj):
            assert_no_float(value, f"{path}[{i}]")


def _reject_float(literal: str) -> float:
    raise AssertionError(f"float literal in response body: {literal}")


def check_body(response: Any) -> None:
    if "json" in response.get("Content-Type", ""):
        # parse_float catches `1.0` in the raw body, which a Python round trip would hide.
        assert_no_float(json.loads(response.content, parse_float=_reject_float))


class CheckedClient(APIClient):
    def get(self, path: str, data: Any = None, follow: bool = False, **extra: Any) -> Any:  # type: ignore[override]
        response = super().get(path, data, follow, **extra)
        check_body(response)
        return response


@pytest.fixture
def anon_client() -> CheckedClient:
    return CheckedClient()


@pytest.fixture
def api_client(db: None) -> CheckedClient:
    user = User.objects.create_user("api-test-user")
    client = CheckedClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {issue_tokens(user).access}")
    return client
