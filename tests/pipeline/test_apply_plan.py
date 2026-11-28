import importlib.util
from pathlib import Path
from types import ModuleType

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / ".github/workflows/scripts/apply-plan.py"


@pytest.fixture
def apply_plan(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    monkeypatch.setenv("GITHUB_REPOSITORY", "owner/repo")
    spec = importlib.util.spec_from_file_location("apply_plan", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_dependency_on_a_key_in_the_same_file(apply_plan: ModuleType) -> None:
    assert apply_plan.dep_number("M2-2", {"M2-2": 20}, {"M2-2": 99}) == 20


def test_dependency_on_an_issue_the_file_does_not_list(apply_plan: ModuleType) -> None:
    # A corrections file lists only the issues it changes (#91 depended on M2-1).
    assert apply_plan.dep_number("M2-1", {"M2-2": 20}, {"M2-1": 16}) == 16


def test_dependency_by_issue_number(apply_plan: ModuleType) -> None:
    assert apply_plan.dep_number("#16", {}, {}) == 16
    assert apply_plan.dep_number(16, {}, {}) == 16


def test_unknown_dependency_names_itself(apply_plan: ModuleType) -> None:
    with pytest.raises(ValueError, match="'M9-9'"):
        apply_plan.dep_number("M9-9", {}, {})
