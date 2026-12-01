"""Every expected Money in the acceptance suite comes from `api_helpers.money`.

The acceptance suite only runs on staging, so a hand-built Money dict that misses a field the
API has since grown fails a deploy rather than CI (it happened when #319 added `exponent`).
This guard runs in `make check` and refuses any dict with both an `amount` and a `currency`
key outside the few places listed below, naming the file and line.
"""

import ast
from pathlib import Path

ACCEPTANCE = Path(__file__).parent / "acceptance"

# (module, enclosing function) pairs whose amount-and-currency dicts are not API Money.
NOT_MONEY = {
    ("api_helpers.py", "money"): "the helper itself",
    ("insights_data.py", "add_transaction"): "Transaction model fields",
    ("insights_data.py", "add_raw_transaction"): "Transaction model fields",
    ("scenario.py", "Scenario._wire"): "a BankSync transaction on the wire",
    ("scenario.py", "Scenario._balance"): "a BankSync balance on the wire",
}


def _keys(node: ast.AST) -> set[str]:
    """The string keys of a dict literal or a `dict(...)` call; empty for anything else."""
    if isinstance(node, ast.Dict):
        return {k.value for k in node.keys if isinstance(k, ast.Constant) and type(k.value) is str}
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "dict":
        return {kw.arg for kw in node.keywords if kw.arg is not None}
    return set()


class _Finder(ast.NodeVisitor):
    def __init__(self, module: str) -> None:
        self.module = module
        self.scope: list[str] = []
        self.found: list[int] = []

    def _enter(self, node: ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        self.scope.append(node.name)
        self.generic_visit(node)
        self.scope.pop()

    visit_ClassDef = visit_FunctionDef = visit_AsyncFunctionDef = _enter

    def generic_visit(self, node: ast.AST) -> None:
        if {"amount", "currency"} <= _keys(node):
            here = (self.module, ".".join(self.scope))
            if here not in NOT_MONEY:
                self.found.append(node.lineno)  # type: ignore[attr-defined]
        super().generic_visit(node)


def hand_built_money(source: str, module: str) -> list[str]:
    """`module:line` for each amount-and-currency dict in `source` that `NOT_MONEY` doesn't
    excuse."""
    finder = _Finder(module)
    finder.visit(ast.parse(source, filename=module))
    return [f"{module}:{line}" for line in finder.found]


def _modules() -> list[Path]:
    return sorted(ACCEPTANCE.rglob("*.py"))


# A little below the 49 modules there were when this was set. Raise it as the suite grows.
MIN_MODULES = 45


def too_few_modules(modules: list[Path]) -> str | None:
    """Why `modules` is too few for the guard's pass to mean anything, or None if enough."""
    if len(modules) >= MIN_MODULES:
        return None
    return f"found {len(modules)} acceptance modules under {ACCEPTANCE}, expected {MIN_MODULES}+"


def test_acceptance_suite_builds_money_only_with_the_helper() -> None:
    found = [
        hit
        for path in _modules()
        for hit in hand_built_money(path.read_text(), path.relative_to(ACCEPTANCE).as_posix())
    ]
    assert not found, (
        "build expected Money with tests.acceptance.api_helpers.money(), not by hand: "
        + ", ".join(found)
    )


def test_the_guard_finds_the_acceptance_modules() -> None:
    modules = _modules()
    names = {path.name for path in modules}
    assert {"api_helpers.py", "test_api_spending.py", "test_insights_refunds.py"} <= names
    assert too_few_modules(modules) is None


def test_finding_fewer_modules_than_the_minimum_fails() -> None:
    """A moved directory or broken glob would leave the guard checking almost nothing."""
    modules = [ACCEPTANCE / f"test_{n}.py" for n in range(MIN_MODULES)]
    assert too_few_modules(modules) is None
    message = too_few_modules(modules[:-1])
    assert message and str(MIN_MODULES - 1) in message


def test_a_hand_built_money_dict_is_named_with_its_line() -> None:
    source = (
        "def test_spend():\n"
        "    expected = {'amount': 3500, 'currency': 'GBP'}\n"
        "    nested = {'total': {'amount': 1, 'currency': 'GBP', 'exponent': 2}}\n"
        "    called = dict(amount=1, currency='GBP')\n"
    )
    assert hand_built_money(source, "test_new.py") == [
        "test_new.py:2",
        "test_new.py:3",
        "test_new.py:4",
    ]


def test_module_level_and_class_level_dicts_are_caught() -> None:
    source = (
        "EXPECTED = {'amount': 1, 'currency': 'GBP'}\n"
        "class TestThing:\n"
        "    def test_it(self):\n"
        "        assert got == {'currency': 'EUR', 'amount': 2, 'exponent': 2}\n"
    )
    assert hand_built_money(source, "test_new.py") == ["test_new.py:1", "test_new.py:4"]


def test_an_excused_function_is_excused_only_in_its_own_module() -> None:
    source = "def add_transaction():\n    return {'amount': 1, 'currency': 'GBP'}\n"
    assert hand_built_money(source, "insights_data.py") == []
    assert hand_built_money(source, "test_other.py") == ["test_other.py:2"]


def test_a_nested_function_inside_an_excused_one_is_not_excused() -> None:
    source = (
        "def add_transaction():\n"
        "    def expected():\n"
        "        return {'amount': 1, 'currency': 'GBP'}\n"
    )
    assert hand_built_money(source, "insights_data.py") == ["insights_data.py:3"]


def test_dicts_with_only_one_of_the_keys_pass() -> None:
    source = (
        "a = {'amount': 1}\n"
        "b = {'currency': 'GBP'}\n"
        "c = {'amount_reporting': 1, 'currency': 'GBP'}\n"
    )
    assert hand_built_money(source, "test_new.py") == []


def _qualnames(node: ast.AST, prefix: str = "") -> set[str]:
    names: set[str] = set()
    for child in ast.iter_child_nodes(node):
        if isinstance(child, ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef):
            names.add(prefix + child.name)
            names |= _qualnames(child, prefix + child.name + ".")
        else:
            names |= _qualnames(child, prefix)
    return names


def test_every_excuse_still_points_at_a_real_function() -> None:
    """A stale entry would quietly excuse whatever later takes that name."""
    for module, qualname in NOT_MONEY:
        tree = ast.parse((ACCEPTANCE / module).read_text())
        assert qualname in _qualnames(tree), f"{module} has no {qualname}"
