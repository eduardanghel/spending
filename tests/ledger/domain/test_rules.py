import pytest

from ledger.domain.rules import (
    RuleSpec,
    RuleTarget,
    compiles,
    first_category,
    first_flow_kind,
    fold,
    matches,
    order,
)


def rule(id: int = 1, **kw: object) -> RuleSpec:
    base: dict[str, object] = {
        "id": id,
        "source": "manual",
        "priority": 0,
        "merchant_regex": "",
        "merchant_exact": "",
        "account_id": None,
        "amount_min": None,
        "amount_max": None,
        "category_id": 1,
        "flow_kind": "",
    }
    base.update(kw)
    return RuleSpec(**base)  # type: ignore[arg-type]


def target(merchant: str = "Shop", account_id: int = 1, amount: int = -300) -> RuleTarget:
    return RuleTarget(merchant=merchant, account_id=account_id, amount=amount)


def test_order_manual_before_learned_then_priority_then_id() -> None:
    a = rule(1, source="manual", priority=0)
    b = rule(2, source="learned", priority=100)
    c = rule(3, source="manual", priority=5)
    d = rule(0, source="manual", priority=0)
    assert order([a, b, c]) == [c, a, b]
    assert order([a, d]) == [d, a]


def test_fields_come_from_different_rules() -> None:
    a = rule(1, priority=10, category_id=None, flow_kind="saving_investing")
    b = rule(2, priority=1, category_id=7)
    rules = order([b, a])
    assert first_flow_kind(rules, target()) == a
    assert first_category(rules, target()) == b


def test_all_conditions_must_match() -> None:
    r = rule(merchant_regex="shop", account_id=3, amount_min=-500, amount_max=-100)
    assert matches(r, target("Shop", 3, -300))
    assert not matches(r, target("Other", 3, -300))
    assert not matches(r, target("Shop", 4, -300))
    assert not matches(r, target("Shop", 3, -99))
    assert not matches(r, target("Shop", 3, -501))
    assert matches(r, target("Shop", 3, -500))
    assert matches(r, target("Shop", 3, -100))


def test_regex_is_case_insensitive_search_over_folded_merchant() -> None:
    assert matches(rule(merchant_regex="coffee"), target("  The  COFFEE Shop "))
    assert matches(rule(merchant_regex="the coffee"), target("  The  COFFEE Shop "))


def test_exact_matches_folded_whole_merchant_only() -> None:
    r = rule(merchant_exact="acme ltd")
    assert matches(r, target("ACME  Ltd"))
    assert not matches(r, target("ACME Ltd 42"))
    assert matches(rule(merchant_exact="ACME  Ltd"), target("acme ltd"))


def test_invalid_regex_never_matches() -> None:
    r = rule(merchant_regex="(")
    assert not matches(r, target("anything ("))
    assert first_category([r], target()) is None
    assert not compiles("(")
    assert compiles("a+")


def test_blank_merchant_matches_only_rules_without_merchant_condition() -> None:
    blank = target("   ")
    assert not matches(rule(merchant_regex=".*"), blank)
    assert not matches(rule(merchant_exact="x"), blank)
    assert matches(rule(account_id=1), blank)


def test_first_category_skips_rules_without_category() -> None:
    a = rule(1, category_id=None, flow_kind="transfer")
    assert first_category([a], target()) is None
    assert first_flow_kind([rule(2)], target()) is None


def test_fold_casefolds_and_collapses_whitespace() -> None:
    assert fold("  A \t B\nc ") == "a b c"


@pytest.mark.parametrize(
    ("raw", "folded"),
    [
        ("Netflix", "netflix"),
        ("  NET   FLIX \t", "net flix"),
        ("Straße", "strasse"),
        ("", ""),
        ("   ", ""),
    ],
)
def test_fold(raw: str, folded: str) -> None:
    assert fold(raw) == folded
