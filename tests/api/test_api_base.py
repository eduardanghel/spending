"""The API's shared glue: auth on every route, no floats, money, paging and the schema."""

import datetime as dt
import re
import uuid
from collections.abc import Callable
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import parse_qs, urlparse

import pytest
import yaml
from django.core.management import call_command
from django.http import HttpResponse
from django.urls import URLPattern, URLResolver, path
from django.urls.resolvers import RoutePattern, get_resolver
from drf_spectacular.generators import SchemaGenerator
from drf_spectacular.utils import extend_schema
from iso4217 import Currency
from rest_framework import serializers
from rest_framework.exceptions import NotFound, ValidationError
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.test import APIClient, APIRequestFactory
from rest_framework.views import APIView

from ledger.models import Transaction
from ledger.services.review import SETTABLE_KINDS
from spending.api import KeysetPagination, MoneyField
from spending.money import MONEY_EXPONENT_MAX, minor_exponent
from spending.urls import build_urlpatterns
from tests.api.conftest import CheckedClient, assert_no_float, check_body

pytestmark = pytest.mark.urls("tests.urlconfs.api")

OPEN_ROUTES = {"api/v1/auth/apple", "api/v1/auth/refresh", "api/v1/auth/logout"}
SAMPLES = {"int": "1", "str": "x", "slug": "x", "uuid": str(uuid.uuid4()), "path": "x"}


def _routes(patterns: list[Any], prefix: str = "") -> list[tuple[str, Any]]:
    found: list[tuple[str, Any]] = []
    for p in patterns:
        assert isinstance(p.pattern, RoutePattern), f"cannot exercise regex route {p.pattern}"
        route = prefix + str(p.pattern)
        if isinstance(p, URLResolver):
            found += _routes(p.url_patterns, route)
        else:
            assert isinstance(p, URLPattern)
            found.append((route, p.callback))
    return found


def _fill(route: str) -> str:
    def sample(m: re.Match[str]) -> str:
        converter = m.group(1) or "str"
        assert converter in SAMPLES, f"no sample for converter {converter!r} in {route}"
        return SAMPLES[converter]

    return "/" + re.sub(r"<(?:(\w+):)?\w+>", sample, route)


def _methods(callback: Any) -> list[str]:
    if hasattr(callback, "actions"):
        return sorted(callback.actions)
    cls = getattr(callback, "cls", None)
    assert cls is not None, f"cannot tell the methods of {callback}"
    # OPTIONS and HEAD are left out: DRF answers them for every view, so they add nothing.
    return [m for m in cls.http_method_names if m not in ("options", "head") and hasattr(cls, m)]


def test_every_route_needs_auth(anon_client: APIClient) -> None:
    resolver = get_resolver("tests.urlconfs.api")
    assert [str(p.pattern) for p in resolver.url_patterns] == [
        str(p.pattern) for p in build_urlpatterns("api")
    ]
    routes = [(r, cb) for r, cb in _routes(resolver.url_patterns) if r.startswith("api/v1/")]
    assert {"api/v1/auth/me", "api/v1/schema"} <= {r for r, _ in routes}
    checked = 0
    for route, callback in routes:
        if route in OPEN_ROUTES:
            continue
        methods = _methods(callback)
        assert methods, f"{route} has no methods to check"
        for method in methods:
            response = anon_client.generic(method.upper(), _fill(route))
            status = response.status_code
            assert status == 401, f"{method.upper()} {route} -> {status}"
            checked += 1
    assert checked >= 2


def test_assert_no_float_catches_floats() -> None:
    assert_no_float({"a": [1, {"b": "1.5"}], "c": None})
    with pytest.raises(AssertionError):
        assert_no_float({"a": [{"b": 1.5}]})


def test_body_check_rejects_a_float_literal() -> None:
    check_body(HttpResponse(b'{"amount": 100}', content_type="application/json"))
    with pytest.raises(AssertionError):
        check_body(HttpResponse(b'{"amount": 1.0}', content_type="application/json"))


def test_no_float_in_any_response(api_client: CheckedClient) -> None:
    # The client checks every GET; this one proves it is wired up on real endpoints.
    assert api_client.get("/api/v1/auth/me").status_code == 200
    assert api_client.get("/api/v1/schema", HTTP_ACCEPT="application/json").status_code == 200


def test_schema_is_served_with_bearer_auth(api_client: CheckedClient) -> None:
    doc = yaml.safe_load(api_client.get("/api/v1/schema").content)
    scheme = doc["components"]["securitySchemes"]["bearerAuth"]
    assert scheme == {"type": "http", "scheme": "bearer"}


def test_money_field_becomes_a_reusable_money_component() -> None:
    class Row(serializers.Serializer[Any]):
        price = MoneyField("amount", "currency")
        other = MoneyField("amount", "currency")

    class RowView(APIView):
        @extend_schema(responses=Row)
        def get(self, request: Request) -> Response:
            return Response({})

    doc = SchemaGenerator(patterns=[path("t", RowView.as_view())]).get_schema(public=True)  # type: ignore[no-untyped-call]
    money = doc["components"]["schemas"]["Money"]
    assert money["properties"]["amount"]["type"] == "integer"
    assert money["properties"]["amount"]["format"] == "int64"
    assert money["properties"]["currency"]["type"] == "string"
    price = doc["components"]["schemas"]["Row"]["properties"]["price"]
    assert price["nullable"] is True and price["readOnly"] is True
    assert "Money" in str(price)


def test_openapi_up_to_date(tmp_path: Path) -> None:
    fresh = tmp_path / "openapi.yaml"
    call_command(
        "spectacular",
        "--urlconf",
        "tests.urlconfs.api",
        "--file",
        str(fresh),
        "--validate",
        "--fail-on-warn",
    )
    committed = Path(__file__).parents[2] / "openapi.yaml"
    assert committed.read_bytes() == fresh.read_bytes(), "openapi.yaml is stale: run `make schema`"


def test_money_field() -> None:
    field = MoneyField("amount", "currency")
    assert field.to_representation(SimpleNamespace(amount=-1234, currency="GBP")) == {
        "amount": -1234,
        "currency": "GBP",
        "exponent": 2,
    }
    assert field.read_only


@pytest.mark.parametrize("amount", [Decimal("12.50"), Decimal("12"), 12.5, 12.0, True, "12"])
def test_money_field_refuses_anything_but_an_int(amount: object) -> None:
    # int() would quietly truncate 12.50 to 12, or pass a float through as whole pence.
    field = MoneyField("amount", "currency")
    with pytest.raises(TypeError, match="int minor units"):
        field.to_representation(SimpleNamespace(amount=amount, currency="GBP"))


def test_money_field_with_other_attribute_names() -> None:
    field = MoneyField("amount_gbp", "reporting_currency")
    obj = SimpleNamespace(amount_gbp=5, reporting_currency="GBP", amount=1, currency="USD")
    assert field.to_representation(obj) == {
        "amount": 5,
        "currency": "GBP",
        "exponent": 2,
    }


@pytest.mark.parametrize(
    ("amount", "currency", "exponent"),
    [(1500, "JPY", 0), (1234, "KWD", 3), (1, "CLF", 4), (31240, "GBP", 2)],
)
def test_money_exponent_follows_iso(amount: int, currency: str, exponent: int) -> None:
    field = MoneyField("amount", "currency")
    out = field.to_representation(SimpleNamespace(amount=amount, currency=currency))
    assert out == {"amount": amount, "currency": currency, "exponent": exponent}
    assert out["exponent"] == minor_exponent(currency)


def test_money_null_stays_null() -> None:
    field = MoneyField("amount", "currency")
    assert field.to_representation(SimpleNamespace(amount=None, currency="GBP")) is None


def test_schema_money_requires_exponent() -> None:
    doc = SchemaGenerator(urlconf="tests.urlconfs.api").get_schema(public=True)  # type: ignore[no-untyped-call]
    money = doc["components"]["schemas"]["Money"]
    assert {"amount", "currency", "exponent"} <= set(money["required"])
    assert money["properties"]["exponent"]["type"] == "integer"


# --- keyset paging ---------------------------------------------------------------------


def _page(rows: Any, query: str = "") -> tuple[list[Transaction], Any]:
    request = Request(APIRequestFactory().get("/api/v1/x" + query))
    paginator = KeysetPagination()
    page = paginator.paginate_queryset(rows, request)
    return page, paginator.get_paginated_response([t.pk for t in page]).data


def _walk(limit: int) -> list[list[int]]:
    pages: list[list[int]] = []
    query = f"?limit={limit}"
    while True:
        page, data = _page(Transaction.objects.all(), query)
        pages.append([t.pk for t in page])
        assert data["previous"] is None
        if data["next"] is None:
            return pages
        query = "?" + urlparse(data["next"]).query
        assert f"limit={limit}" in query


@pytest.mark.django_db
def test_keyset_pages_cover_every_row_once_with_shared_dates(
    make_txn: Callable[..., Transaction],
) -> None:
    days = [dt.date(2026, 11, 3)] * 7 + [dt.date(2026, 11, 2)] * 2 + [dt.date(2026, 11, 1)] * 4
    # Insert out of order so id order and date order disagree.
    for day in reversed(days):
        make_txn(booked_on=day)
    rows = sorted(Transaction.objects.all(), key=lambda t: (t.booked_on, t.pk), reverse=True)
    expected = [t.pk for t in rows]
    for limit in (1, 3, 5, 13, 100):
        pages = _walk(limit)
        assert [pk for page in pages for pk in page] == expected
        assert all(len(p) <= limit for p in pages)


@pytest.mark.django_db
def test_keyset_exact_multiple_has_no_empty_last_page(
    make_txn: Callable[..., Transaction],
) -> None:
    for _ in range(4):
        make_txn()
    assert [len(p) for p in _walk(2)] == [2, 2]


@pytest.mark.django_db
def test_keyset_stable_when_new_rows_arrive(make_txn: Callable[..., Transaction]) -> None:
    for _ in range(4):
        make_txn()
    first, data = _page(Transaction.objects.all(), "?limit=2")
    make_txn(booked_on=dt.date(2026, 12, 1))  # newest row lands between page loads
    second, _ = _page(Transaction.objects.all(), "?" + urlparse(data["next"]).query)
    assert not {t.pk for t in first} & {t.pk for t in second}
    assert len(second) == 2


@pytest.mark.django_db
def test_keyset_limit_defaults_and_caps(make_txn: Callable[..., Transaction]) -> None:
    for _ in range(105):
        make_txn()
    assert len(_page(Transaction.objects.all())[0]) == 50
    assert len(_page(Transaction.objects.all(), "?limit=1000")[0]) == 100
    with pytest.raises(ValidationError):
        _page(Transaction.objects.all(), "?limit=abc")
    with pytest.raises(ValidationError):
        _page(Transaction.objects.all(), "?limit=0")


@pytest.mark.django_db
@pytest.mark.parametrize(
    "cursor", ["!!!", "bm90LWEtY3Vyc29y", "MjAyNi0xMy0wMXwx", "MjAyNi0xMS0wMXx4", "é"]
)
def test_keyset_malformed_cursor_is_a_client_error(cursor: str) -> None:
    with pytest.raises(NotFound):
        _page(Transaction.objects.all(), f"?cursor={cursor}")


@pytest.mark.django_db
def test_keyset_next_link_keeps_other_query_params(make_txn: Callable[..., Transaction]) -> None:
    for _ in range(3):
        make_txn()
    _, data = _page(Transaction.objects.all(), "?limit=2&x=1")
    query = parse_qs(urlparse(data["next"]).query)
    assert query["x"] == ["1"] and query["limit"] == ["2"] and "cursor" in query


def test_keyset_schema_describes_the_envelope_and_params() -> None:
    paginator = KeysetPagination()
    schema = paginator.get_paginated_response_schema({"type": "array"})
    assert set(schema["properties"]) == {"next", "previous", "results"}
    params = {p["name"]: p for p in paginator.get_schema_operation_parameters(None)}  # type: ignore[arg-type]
    assert params["limit"]["schema"]["maximum"] == 100
    assert "cursor" in params


@pytest.mark.django_db
def test_keyset_refuses_a_queryset_the_caller_already_ordered() -> None:
    # Paging always orders by (booked_on, id), so a caller's own order would be dropped.
    with pytest.raises(ValueError, match="unordered"):
        _page(Transaction.objects.order_by("amount"))


def _committed_operations() -> dict[str, dict[str, Any]]:
    doc = yaml.safe_load((Path(__file__).parents[2] / "openapi.yaml").read_text())
    return {op["operationId"]: op for item in doc["paths"].values() for op in item.values()}


def test_schema_tells_the_client_how_each_paged_list_refuses_a_cursor() -> None:
    # The Swift client restarts a list on either answer, so it needs to know both.
    ops = _committed_operations()
    transactions = ops["transactions"]
    assert "malformed `cursor` answers 404" in transactions["description"]
    assert "bad `limit` or filter answers 400" in transactions["description"]
    (cursor,) = [p for p in transactions["parameters"] if p["name"] == "cursor"]
    assert "404" in cursor["description"]
    assert "malformed `cursor` or `limit` answers 400" in ops["review"]["description"]


def test_schema_says_where_a_thinned_net_worth_series_starts() -> None:
    assert (
        "first Sunday on or after the first snapshot"
        in (_committed_operations()["net_worth"]["description"])
    )


def test_schema_lists_what_each_resolve_action_takes() -> None:
    # The Swift client builds its request types from these properties (#233).
    doc = yaml.safe_load((Path(__file__).parents[2] / "openapi.yaml").read_text())
    body = doc["components"]["schemas"]["ReviewResolve"]
    assert set(body["properties"]) == {
        "action",
        "category_id",
        "apply_to_similar",
        "other_id",
        "kind",
    }
    assert body["required"] == ["action"]
    for name in ("category_id", "apply_to_similar", "other_id", "kind"):
        assert body["properties"][name].get("description"), f"{name} says nothing"


def test_schema_names_the_settable_kind_enum() -> None:
    # The Swift client takes its type names from these, so a generic name won't do.
    doc = yaml.safe_load((Path(__file__).parents[2] / "openapi.yaml").read_text())
    schemas = doc["components"]["schemas"]
    assert "KindEnum" not in schemas
    assert schemas["SettableFlowKindEnum"]["enum"] == sorted(SETTABLE_KINDS)
    kind = schemas["ReviewResolve"]["properties"]["kind"]
    assert "#/components/schemas/SettableFlowKindEnum" in str(kind)


def test_schema_declares_the_error_answers_each_edit_can_give() -> None:
    ops = _committed_operations()
    expected = {
        "review_resolve": {"204", "400", "409"},
        "create_valuation": {"201", "400"},
        "set_budgets": {"200", "400"},
        "edit_subscription": {"200", "400", "404"},
    }
    got = {name: set(ops[name]["responses"]) for name in expected}
    assert got == expected
    # A 409 covers more than an item resolved already, and the description has to say so.
    resolve = ops["review_resolve"]["description"]
    assert "malformed or unknown id" in resolve, resolve
    assert "action that doesn't fit the item" in resolve, resolve


# Operations allowed a non-JSON request body (a file upload). Chunk 2 adds import_statement.
NON_JSON_BODY_OPERATIONS = {"import_statement"}


def test_schema_write_bodies_are_json_only() -> None:
    doc = SchemaGenerator(urlconf="tests.urlconfs.api").get_schema(public=True)  # type: ignore[no-untyped-call]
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
    assert inspected > 0, "no request bodies in the schema; nothing was checked"
    assert not offenders


def test_form_body_is_refused(
    api_client: CheckedClient, make_txn: Callable[..., Transaction]
) -> None:
    row = make_txn()
    response = api_client.patch(
        f"/api/v1/transactions/{row.id}",
        "category=1",
        content_type="application/x-www-form-urlencoded",
    )
    assert response.status_code == 415


def test_schema_bounds_the_money_exponent_by_the_largest_iso_one() -> None:
    # The Swift client sizes its decimal handling from this; ISO 4217 tops out at 4 (CLF, UYW).
    doc = yaml.safe_load((Path(__file__).parents[2] / "openapi.yaml").read_text())
    exponent = doc["components"]["schemas"]["Money"]["properties"]["exponent"]
    assert (exponent["minimum"], exponent["maximum"]) == (0, 4)


def test_no_iso_currency_has_an_exponent_above_the_schema_bound() -> None:
    # If the ISO list ever grows a larger one, the API would send a value its schema forbids.
    assert max(c.exponent or 0 for c in Currency) == MONEY_EXPONENT_MAX
