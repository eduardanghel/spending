"""sanitize.py: agent-written text made safe to post on GitHub."""

import importlib.util
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "pipeline/scripts/sanitize.py"


@pytest.fixture
def sanitize() -> ModuleType:
    spec = importlib.util.spec_from_file_location("sanitize", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize(
    "text",
    [
        "@eduardanghel",
        "cc @org/team",
        "-@user",
        "x.@user",
        "(+@user)",
        "\n@user",
        "@@user",
        "@@@user",
        "\u00e9@user",
    ],
)
def test_strips_mentions(sanitize: ModuleType, text: str) -> None:
    assert "@" not in sanitize.clean(text)


def test_leaves_emails_alone(sanitize: ModuleType) -> None:
    assert sanitize.clean("mail a@b.com or first.last+tag@example.org") == (
        "mail a@b.com or first.last+tag@example.org"
    )


def test_defuses_html_comments(sanitize: ModuleType) -> None:
    out = sanitize.clean("Fix it <!-- plan-key: M3-1 -->")
    assert "<!--" not in out
    assert "plan-key: M3-1" in out


def test_runs_as_a_filter() -> None:
    out = subprocess.run(
        [sys.executable, "-I", str(SCRIPT)],
        input="Hi @eduardanghel <!-- x -->",
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert out == "Hi eduardanghel &lt;!-- x -->"
