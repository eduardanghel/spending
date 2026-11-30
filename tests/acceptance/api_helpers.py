"""Reading the deployed API from acceptance tests.

Staging holds other data and a sync can write while a test runs, so checks that read moving
data go through `retry`, and only the last failure counts.
"""

import time
from collections.abc import Callable
from typing import Any

from tests.acceptance.conftest import Fetch

ATTEMPTS = 3
RETRY_PAUSE_SECONDS = 2


def retry(check: Callable[[], None]) -> None:
    """Run a check that reads moving data; only the last failure counts."""
    for attempt in range(ATTEMPTS):
        try:
            return check()
        except AssertionError:
            if attempt == ATTEMPTS - 1:
                raise
            time.sleep(RETRY_PAUSE_SECONDS)


def money_is_int(value: Any, path: str = "body") -> None:
    """Every `{amount, currency}` in a body has an int amount, so no float slipped in."""
    if isinstance(value, dict):
        if "amount" in value and "currency" in value:
            assert type(value["amount"]) is int, f"{path}.amount {value['amount']!r} is not an int"
        for key, inner in value.items():
            money_is_int(inner, f"{path}.{key}")
    elif isinstance(value, list):
        for n, inner in enumerate(value):
            money_is_int(inner, f"{path}[{n}]")


def read(fetch: Fetch, token: str, path: str) -> Any:
    """GET `path` with a bearer token, expecting a 200 whose money amounts are all ints."""
    resp = fetch(path, headers={"Authorization": f"Bearer {token}"})
    assert resp.status == 200, f"{path} got {resp.status}"
    money_is_int(resp.body)
    return resp.body
