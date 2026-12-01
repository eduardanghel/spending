"""The API reference: every live operation explains itself in the schema, so the docs page
and the generated Swift client carry the same words."""

import re
from pathlib import Path
from typing import Any

import pytest
import yaml
from drf_spectacular.validation import validate_schema

from spending import api_docs

ROOT = Path(__file__).parents[2]
METHODS = {"get", "put", "post", "patch", "delete"}


def operations(doc: dict[str, Any]) -> list[tuple[str, str, dict[str, Any]]]:
    return [
        (method, route, op)
        for route, item in doc.get("paths", {}).items()
        for method, op in item.items()
        if method in METHODS
    ]


def live() -> dict[str, Any]:
    doc: dict[str, Any] = yaml.safe_load((ROOT / "openapi.yaml").read_text())
    return doc


def test_every_live_operation_has_a_summary_and_description() -> None:
    missing = [
        f"{method.upper()} {route}"
        for method, route, op in operations(live())
        if not op.get("summary", "").strip() or not op.get("description", "").strip()
    ]
    assert not missing, f"give these a summary and description in extend_schema: {missing}"


def planned() -> dict[str, Any]:
    doc: dict[str, Any] = yaml.safe_load((ROOT / "openapi.planned.yaml").read_text())
    return doc


def same_route(route: str) -> str:
    """Path parameters compared by position, not name."""
    return re.sub(r"\{[^}]*\}", "{}", route)


def test_merged_schema_is_valid_openapi() -> None:
    validate_schema(api_docs.merged_schema())  # type: ignore[no-untyped-call]  # untyped upstream


def test_merged_schema_keeps_every_live_operation_untouched() -> None:
    merged = api_docs.merged_schema()
    for method, route, op in operations(live()):
        assert merged["paths"][route][method] == {**op}


def test_every_planned_operation_is_tagged_described_and_needs_a_token() -> None:
    merged = api_docs.merged_schema()
    for method, route, _ in operations(planned()):
        op = merged["paths"][route][method]
        assert op["tags"] == ["planned"], f"{method} {route}"
        assert op["summary"].strip() and op["description"].strip(), f"{method} {route}"
        assert set(op["x-planned"]) == {"milestone", "issue"}, f"{method} {route}"
        assert op["security"] == [{"bearerAuth": []}], f"{method} {route}"


def test_a_shipped_endpoint_is_no_longer_planned() -> None:
    shipped = {(m, same_route(r)) for m, r, _ in operations(live())}
    both = sorted(
        f"{m.upper()} {r}" for m, r, _ in operations(planned()) if (m, same_route(r)) in shipped
    )
    assert not both, f"these are live now, so delete them from openapi.planned.yaml: {both}"


def test_planned_schemas_do_not_shadow_live_ones() -> None:
    clash = sorted(set(planned()["components"]["schemas"]) & set(live()["components"]["schemas"]))
    assert not clash, f"openapi.yaml now defines these, so drop them from planned: {clash}"


def test_merging_adds_planned_operations_and_schemas() -> None:
    # The planned file can be empty between milestones, so this uses a made-up one.
    live_doc: dict[str, Any] = {
        "paths": {"/a": {"get": {"summary": "x"}}},
        "components": {"schemas": {"Money": {}}},
    }
    planned_doc: dict[str, Any] = {
        "paths": {"/b": {"post": {"summary": "y", "tags": ["planned"]}}},
        "components": {"schemas": {"Upload": {"type": "object"}}},
    }
    merged = api_docs.merge(live_doc, planned_doc)
    assert merged["paths"]["/a"] == {"get": {"summary": "x"}}
    assert merged["paths"]["/b"]["post"] == {
        "summary": "y",
        "tags": ["planned"],
        "security": [{"bearerAuth": []}],
    }
    assert merged["components"]["schemas"] == {"Money": {}, "Upload": {"type": "object"}}
    assert "/b" not in live_doc["paths"]


def test_merging_refuses_a_clash() -> None:
    live_doc: dict[str, Any] = {
        "paths": {"/a": {"get": {"summary": "x"}}},
        "components": {"schemas": {}},
    }
    clash: dict[str, Any] = {
        "paths": {"/a": {"get": {"summary": "y"}}},
        "components": {"schemas": {}},
    }
    with pytest.raises(ValueError, match="GET /a"):
        api_docs.merge(live_doc, clash)
    clash = {"paths": {}, "components": {"schemas": {"Money": {}}}}
    live_doc["components"]["schemas"]["Money"] = {}
    with pytest.raises(ValueError, match="Money"):
        api_docs.merge(live_doc, clash)


def spec_routes() -> set[tuple[str, str]]:
    """Every (method, route) in the spec's "API for iOS" table, as /api/v1 routes. A cell
    holds one or more `METHOD[/METHOD] /path[, /path]` groups separated by `;`."""
    text = (ROOT / "docs" / "spec.md").read_text()
    table = text.split("| Method + path |", 1)[1].split("\n\n", 1)[0]
    routes: set[tuple[str, str]] = set()
    for line in table.splitlines()[2:]:
        cell = re.split(r"(?<!\\)\|", line)[1].strip()
        for group in cell.split(";"):
            methods, _, paths = group.strip().partition(" ")
            for raw in paths.replace("\\|", "|").split(","):
                route = "/api/v1" + raw.strip().split("?")[0]
                routes |= {(m.lower(), same_route(route)) for m in methods.split("/")}
    return routes


def test_every_endpoint_in_the_spec_is_live_or_planned() -> None:
    known = {(m, same_route(r)) for doc in (live(), planned()) for m, r, _ in operations(doc)}
    routes = spec_routes()
    assert ("patch", "/api/v1/trips/{}") in routes  # the parser reads `;` groups
    missing = sorted(f"{m.upper()} {r}" for m, r in routes - known)
    assert not missing, f"docs/spec.md lists these, but neither schema has them: {missing}"
