"""What the deployed API promises its clients: JSON-only writes and self-describing money."""

from typing import Any

import yaml

from spending.money import minor_exponent
from tests.acceptance.api_helpers import read
from tests.acceptance.fetching import Fetch

# Same allow-list as tests/api/test_api_base.py: the statement upload is multipart.
NON_JSON_BODY_OPERATIONS = {"import_statement"}


def test_deployed_schema_writes_are_json_only(fetch: Fetch, api_token: str) -> None:
    resp = fetch("/api/v1/schema", headers={"Authorization": f"Bearer {api_token}"})
    assert resp.status == 200, f"/api/v1/schema got {resp.status}"
    doc = resp.body if isinstance(resp.body, dict) else yaml.safe_load(resp.body)
    offenders = {}
    inspected = 0
    for route, methods in doc["paths"].items():
        for method, op in methods.items():
            body = op.get("requestBody") if isinstance(op, dict) else None
            if not body or op.get("operationId") in NON_JSON_BODY_OPERATIONS:
                continue
            inspected += 1
            if set(body["content"]) != {"application/json"}:
                offenders[f"{method.upper()} {route}"] = sorted(body["content"])
    # A schema with no write bodies would pass without checking anything.
    assert inspected > 0, "no request bodies in the deployed schema; nothing was checked"
    assert not offenders, f"write bodies that are not JSON-only: {offenders}"


def _check_exponents(value: Any, path: str) -> int:
    """Check every `{amount, currency}` object under `value`; return how many there were."""
    found = 0
    if isinstance(value, dict):
        if "amount" in value and "currency" in value:
            found += 1
            currency = value["currency"]
            assert "exponent" in value, f"{path} has no exponent: {value!r}"
            expected = minor_exponent(currency)
            assert value["exponent"] == expected, (
                f"{path}.exponent is {value['exponent']!r}, expected {expected} for {currency}"
            )
        for key, inner in value.items():
            found += _check_exponents(inner, f"{path}.{key}")
    elif isinstance(value, list):
        for n, inner in enumerate(value):
            found += _check_exponents(inner, f"{path}[{n}]")
    return found


def test_money_carries_exponent_on_staging(fetch: Fetch, api_token: str) -> None:
    found = 0
    for path in ("/api/v1/summary", "/api/v1/transactions?limit=5", "/api/v1/widget"):
        found += _check_exponents(read(fetch, api_token, path), path)
    # A walk that finds no money would pass without checking anything.
    assert found > 0, "no Money objects in summary, transactions or widget; nothing was checked"


def test_deployed_schema_bounds_the_money_exponent(fetch: Fetch, api_token: str) -> None:
    # The Swift client sizes its decimal handling from this bound.
    resp = fetch("/api/v1/schema", headers={"Authorization": f"Bearer {api_token}"})
    assert resp.status == 200, f"/api/v1/schema got {resp.status}"
    doc = resp.body if isinstance(resp.body, dict) else yaml.safe_load(resp.body)
    exponent = doc["components"]["schemas"]["Money"]["properties"]["exponent"]
    assert (exponent.get("minimum"), exponent.get("maximum")) == (0, 4), exponent
