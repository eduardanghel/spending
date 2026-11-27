import json
import os
import urllib.request
from collections.abc import Callable
from typing import Any

import pytest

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
