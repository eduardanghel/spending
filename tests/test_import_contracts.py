"""The import-linter config in pyproject.toml must cover every first-party package.

import-linter only checks the packages it is told about. An app added to Django but left out
of `root_packages`, or out of the connector contract's forbidden list, goes unchecked and
nothing fails, so this test reads the config and holds it to the code.
"""

import ast
import copy
import sys
import tomllib
from pathlib import Path
from typing import Any

from django.conf import settings

ROOT = Path(__file__).resolve().parent.parent
PYPROJECT = ROOT / "pyproject.toml"
CONNECTOR_CONTRACT = "Connector contract and SafeError import only the stdlib and spending.errors"

# The two modules the connector contract checks, with the first-party imports each may make.
PURE_MODULES = {
    "connections.connectors.base": {"spending.errors"},
    "spending.errors": set(),
}

# Top-level packages that are not application code, so import-linter doesn't check them.
NOT_APP_CODE = {"tests"}


def first_party_packages(root: Path, installed_apps: list[str]) -> set[str]:
    """Every first-party app in INSTALLED_APPS plus every top-level package in the repo."""
    apps = {app.split(".")[0] for app in installed_apps}
    first_party_apps = {app for app in apps if (root / app).is_dir()}
    packages = {p.parent.name for p in root.glob("*/__init__.py")}
    return (first_party_apps | packages) - NOT_APP_CODE


def contract_problems(config: dict[str, Any], packages: set[str]) -> list[str]:
    """What the import-linter config misses, given the first-party packages."""
    linter = config["tool"]["importlinter"]
    problems = [
        f"{name} is not in root_packages"
        for name in sorted(packages)
        if name not in linter["root_packages"]
    ]
    contracts = [c for c in linter["contracts"] if c["name"] == CONNECTOR_CONTRACT]
    if len(contracts) != 1:
        return [*problems, f"expected one contract named {CONNECTOR_CONTRACT!r}"]
    contract = contracts[0]
    forbidden = contract["forbidden_modules"]
    for name in sorted(packages):
        problems += [
            f"{module} is not forbidden by the connector contract"
            for module in (name, f"{name}.**")
            if module not in forbidden
        ]
    if sorted(contract["source_modules"]) != sorted(PURE_MODULES):
        problems.append("the connector contract's source modules changed")
    if contract.get("as_packages") is not False:
        problems.append("the connector contract must set as_packages = false")
    return problems


def disallowed_imports(source: str, allowed_first_party: set[str]) -> list[str]:
    """Imports in `source` that are neither stdlib nor in `allowed_first_party`."""
    hits: list[str] = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            names = [node.module or ""] if node.level == 0 else ["<relative import>"]
        else:
            continue
        for name in names:
            stdlib = name.split(".")[0] in sys.stdlib_module_names
            if not stdlib and name not in allowed_first_party:
                hits.append(f"{node.lineno}: {name}")
    return hits


def load_config() -> dict[str, Any]:
    with PYPROJECT.open("rb") as f:
        return tomllib.load(f)


def packages_now() -> set[str]:
    return first_party_packages(ROOT, list(settings.INSTALLED_APPS))


def test_config_covers_every_first_party_package() -> None:
    assert contract_problems(load_config(), packages_now()) == []


def test_finds_the_apps_we_know_about() -> None:
    assert {"spending", "connections", "ledger", "insights", "notify", "ops"} <= packages_now()


def test_package_discovery_includes_new_apps_and_skips_tests(tmp_path: Path) -> None:
    for name in ("spending", "tests", "newapp"):
        (tmp_path / name).mkdir()
        (tmp_path / name / "__init__.py").touch()
    (tmp_path / "otherapp").mkdir()
    apps = ["django.contrib.admin", "rest_framework", "otherapp.apps.OtherConfig"]
    assert first_party_packages(tmp_path, apps) == {"spending", "newapp", "otherapp"}


def test_an_app_missing_from_root_packages_fails() -> None:
    config = copy.deepcopy(load_config())
    config["tool"]["importlinter"]["root_packages"].remove("ledger")
    assert contract_problems(config, packages_now()) == ["ledger is not in root_packages"]


def test_a_new_app_missing_everywhere_fails() -> None:
    assert "newapp" not in packages_now()
    assert contract_problems(load_config(), packages_now() | {"newapp"}) == [
        "newapp is not in root_packages",
        "newapp is not forbidden by the connector contract",
        "newapp.** is not forbidden by the connector contract",
    ]


def test_an_app_missing_from_the_forbidden_list_fails() -> None:
    config = copy.deepcopy(load_config())
    contract = next(
        c for c in config["tool"]["importlinter"]["contracts"] if c["name"] == CONNECTOR_CONTRACT
    )
    contract["forbidden_modules"].remove("insights.**")
    assert contract_problems(config, packages_now()) == [
        "insights.** is not forbidden by the connector contract"
    ]


def test_dropping_as_packages_false_fails() -> None:
    config = copy.deepcopy(load_config())
    contract = next(
        c for c in config["tool"]["importlinter"]["contracts"] if c["name"] == CONNECTOR_CONTRACT
    )
    del contract["as_packages"]
    assert contract_problems(config, packages_now()) == [
        "the connector contract must set as_packages = false"
    ]


def test_pure_modules_are_plain_modules_not_packages() -> None:
    # With as_packages = false, import-linter checks only the module itself. If one of these
    # became a package, its submodules would escape the contract.
    for module in PURE_MODULES:
        path = ROOT.joinpath(*module.split("."))
        assert path.with_suffix(".py").is_file(), module
        assert not path.is_dir(), module


def test_pure_modules_import_only_the_stdlib_and_what_the_contract_allows() -> None:
    # import-linter forbids Django, httpx and the apps here. This also catches any other
    # third-party package creeping in.
    for module, allowed in PURE_MODULES.items():
        source = ROOT.joinpath(*module.split(".")).with_suffix(".py").read_text()
        assert disallowed_imports(source, allowed) == [], module


def test_import_scanner_flags_third_party_and_relative_imports() -> None:
    source = (
        "import json\nimport httpx\nfrom datetime import date\n"
        "from spending.errors import SafeError\nfrom spending.money import Money\n"
        "from . import x\nimport pydantic.fields\n"
    )
    assert disallowed_imports(source, {"spending.errors"}) == [
        "2: httpx",
        "5: spending.money",
        "6: <relative import>",
        "7: pydantic.fields",
    ]
