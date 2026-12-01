"""Reading the deployed API from acceptance tests.

Staging holds other data and a sync can write while a test runs, so checks that read moving
data go through `retry`, and only the last failure counts.
"""

import datetime as dt
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from spending.money import minor_exponent
from tests.acceptance.fetching import Fetch

if TYPE_CHECKING:
    from ops.models import SyncRequest

ATTEMPTS = 3
RETRY_PAUSE_SECONDS = 2
# How far the API container's clock may run behind the acceptance job's. NTP keeps Cloud
# Run clocks far closer than this; a 202 blocks other starts for an hour, so widening the
# window this much can't pull in another run's row.
CLOCK_SKEW_MARGIN = dt.timedelta(seconds=30)


def retry(check: Callable[[], None]) -> None:
    """Run a check that reads moving data; only the last failure counts."""
    for attempt in range(ATTEMPTS):
        try:
            return check()
        except AssertionError:
            if attempt == ATTEMPTS - 1:
                raise
            time.sleep(RETRY_PAUSE_SECONDS)


def money(amount: int, currency: str) -> dict[str, Any]:
    """An amount as the API shows it. Every expected Money in the acceptance suite is built
    here, so a change to the Money contract is made once (a unit test enforces this)."""
    if type(amount) is not int:
        raise TypeError(f"money amount {amount!r} must be an int of minor units")
    return {"amount": amount, "currency": currency, "exponent": minor_exponent(currency)}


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


def started_sync_request(before: dt.datetime, execution: str) -> "SyncRequest":
    """The STARTED row a 202 from POST /sync wrote for `execution`.

    `before` is read on this job's clock but the API stamps `requested_at` with its own, so
    the window opens `CLOCK_SKEW_MARGIN` early, and the execution name picks the one row.
    """
    from ops.models import SyncRequest

    rows = list(
        SyncRequest.objects.filter(
            requested_at__gte=before - CLOCK_SKEW_MARGIN,
            status=SyncRequest.Status.STARTED,
            execution=execution,
        )
    )
    assert len(rows) == 1, f"202 said {execution!r} but {len(rows)} STARTED rows store it"
    return rows[0]
