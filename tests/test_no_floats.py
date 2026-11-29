"""Money and domain code must never touch float."""

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def find_floats(source: str, filename: str) -> list[str]:
    hits: list[str] = []
    for node in ast.walk(ast.parse(source, filename)):
        is_name = isinstance(node, ast.Name) and node.id == "float"
        is_const = isinstance(node, ast.Constant) and isinstance(node.value, float)
        if is_name or is_const:
            hits.append(f"{filename}:{node.lineno}")  # type: ignore[attr-defined]
    return sorted(hits)


def test_float_scanner_catches_floats() -> None:
    assert find_floats("x = 1.5\ny = float(2)", "demo.py") == ["demo.py:1", "demo.py:2"]


def test_no_float_in_money_or_domain_code() -> None:
    files = [ROOT / "spending" / "money.py"]
    files += [p for p in ROOT.glob("*/domain/**/*.py") if ".venv" not in p.parts]
    files += (ROOT / "connections" / "connectors" / "files").glob("*.py")
    hits: list[str] = []
    for path in files:
        hits += find_floats(path.read_text(), str(path.relative_to(ROOT)))
    assert hits == []


def test_float_scan_covers_every_domain_package() -> None:
    domains = {p.parent.parent.name for p in ROOT.glob("*/domain/__init__.py")}
    assert {"connections", "ledger"} <= domains
