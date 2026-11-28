import json
import os
import urllib.error
import urllib.request
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Any

import pytest
from django.db.backends.base.base import BaseDatabaseWrapper


@dataclass(frozen=True)
class Response:
    status: int
    headers: dict[str, str]
    body: Any  # parsed JSON, or text when the body isn't JSON


Get = Callable[[str], tuple[int, Any]]
Fetch = Callable[..., Response]


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


def require_env(name: str) -> str:
    """Return an env var; if unset, fail on staging or prod and skip elsewhere."""
    value = os.environ.get(name, "")
    if not value:
        if os.environ.get("ENVIRONMENT") in ("staging", "prod"):
            pytest.fail(f"{name} is not set on {os.environ['ENVIRONMENT']}; cannot check")
        pytest.skip(f"no {name}; run against a database to check")
    return value


@pytest.fixture(scope="session")
def api_url() -> str:
    url = os.environ.get("API_URL", "")
    if not url:
        pytest.fail("API_URL is not set; acceptance tests run against a deployed environment")
    return url.rstrip("/")


@pytest.fixture(scope="session")
def fetch(api_url: str) -> Fetch:
    """GET a URL or path on the deployed API. 4xx and 5xx are returned, not raised."""

    def _fetch(
        url_or_path: str,
        *,
        headers: dict[str, str] | None = None,
        follow_redirects: bool = True,
    ) -> Response:
        url = url_or_path if "://" in url_or_path else api_url + url_or_path
        req = urllib.request.Request(  # noqa: S310
            url, headers={"Accept": "application/json", **(headers or {})}
        )
        opener = urllib.request.build_opener(*([] if follow_redirects else [_NoRedirect]))
        try:
            resp = opener.open(req, timeout=30)
        except urllib.error.HTTPError as err:
            resp = err
        with resp:
            text = resp.read().decode()
            try:
                body: Any = json.loads(text)
            except json.JSONDecodeError:
                body = text
            return Response(resp.status, dict(resp.headers.items()), body)

    return _fetch


@pytest.fixture(scope="session")
def get(fetch: Fetch) -> Get:
    """GET a path on the deployed API and return (status, parsed JSON or text)."""

    def _get(path: str) -> tuple[int, Any]:
        resp = fetch(path)
        return resp.status, resp.body

    return _get


@pytest.fixture(scope="session")
def django_settings() -> None:
    """Configure Django the way the deployed workload does."""
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "spending.settings")
    import django

    django.setup()


@pytest.fixture(scope="session")
def db_connection(django_settings: None) -> Iterator[BaseDatabaseWrapper]:
    """The Django database connection for the deployed environment.

    On staging or prod a missing database fails: a silent skip would mark the
    criterion as passing with no evidence. Elsewhere it skips. Tests using it
    only read, or delete what they write.
    """
    if not os.environ.get("DATABASE_URL"):
        require_env("DATABASE_URL")
    from django.db import connection

    yield connection
