"""The API reference: every live operation explains itself in the schema, so the docs page
and the generated Swift client carry the same words."""

from pathlib import Path
from typing import Any

import yaml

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
