import ast
from pathlib import Path

import pytest

from ledger.domain.country import country_code, country_name

DOMAIN = Path(__file__).parents[3] / "ledger" / "domain"


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("FR", "FR"),
        ("FRA", "FR"),
        ("250", "FR"),
        ("France", "FR"),
        ("gb", "GB"),
        (" ro ", "RO"),
        ("United Kingdom", "GB"),
    ],
)
def test_codes_and_names_give_alpha_2(value: str, expected: str) -> None:
    assert country_code(value) == expected


@pytest.mark.parametrize("value", ["Atlantis", "", "   ", None, "PARIS FR", "XX"])
def test_missing_or_unrecognised_is_blank(value: str | None) -> None:
    assert country_code(value) == ""


@pytest.mark.parametrize("module", ["merchant.py", "country.py"])
def test_no_hardcoded_lists_of_names(module: str) -> None:
    # Architecture 4a: facts about places, merchants and brands come from packages or
    # provider data, never from a list in our code.
    tree = ast.parse((DOMAIN / module).read_text())
    docstrings = {id(n.value) for n in ast.walk(tree) if isinstance(n, ast.Expr)}
    for node in ast.walk(tree):
        if isinstance(node, ast.List | ast.Set | ast.Tuple):
            strings = [
                e for e in node.elts if isinstance(e, ast.Constant) and isinstance(e.value, str)
            ]
            assert not strings, f"{module}:{node.lineno} holds a literal list of strings"
        if isinstance(node, ast.Dict):
            keys = [
                k for k in node.keys if isinstance(k, ast.Constant) and isinstance(k.value, str)
            ]
            assert not keys, f"{module}:{node.lineno} holds a literal table of strings"
        if (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and id(node) not in docstrings
        ):
            assert len(node.value.split()) < 12, f"{module}:{node.lineno} holds a word list"


@pytest.mark.parametrize(
    ("code", "expected"),
    [("JP", "Japan"), ("TW", "Taiwan"), ("GB", "United Kingdom"), ("ZZ", "ZZ"), ("", "")],
)
def test_country_name_is_the_short_english_name(code: str, expected: str) -> None:
    assert country_name(code) == expected
