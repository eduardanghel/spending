import json
import os
import urllib.request
from collections.abc import Callable, Iterator
from typing import Any

import pytest
from django.db.backends.base.base import BaseDatabaseWrapper

Get = Callable[[str], tuple[int, Any]]


@pytest.fixture(scope="session")
def api_url() -> str:
    url = os.environ.get("API_URL", "")
    if not url:
        pytest.fail("API_URL is not set; acceptance tests run against a deployed environment")
    return url.rstrip("/")


@pytest.fixture(scope="session")
def get(api_url: str) -> Get:
    """GET a path on the deployed API and return (status, parsed JSON or text)."""

    def _get(path: str) -> tuple[int, Any]:
        req = urllib.request.Request(api_url + path, headers={"Accept": "application/json"})  # noqa: S310
        with urllib.request.urlopen(req, timeout=30) as resp:  # noqa: S310
            body = resp.read().decode()
            try:
                return resp.status, json.loads(body)
            except json.JSONDecodeError:
                return resp.status, body

    return _get


@pytest.fixture(scope="session")
def db_connection() -> Iterator[BaseDatabaseWrapper]:
    """The Django database connection for the deployed environment.

    Skips while the acceptance job has no database. Tests using it only read,
    or delete what they write.
    """
    if not os.environ.get("DATABASE_URL"):
        pytest.skip("acceptance job has no database until M1-3 (#11)")
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "spending.settings")
    import django
    from django.db import connection

    django.setup()
    yield connection
