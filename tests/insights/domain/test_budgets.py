from insights.domain.budgets import BudgetLine, budget_lines, percent


def test_percent_rounds_down() -> None:
    assert percent(799, 1000) == 79
    assert percent(800, 1000) == 80
    assert percent(2500, 1000) == 250


def test_zero_limit_percent_none() -> None:
    assert percent(500, 0) is None


def test_negative_spend_never_below_zero() -> None:
    assert percent(-300, 1000) == 0


def test_lines_sorted_with_rollup_spend_and_missing_spend() -> None:
    lines = budget_lines({5: (1000, "GBP"), 2: (200, "GBP")}, {5: 999, None: 7}, "GBP")
    assert lines == [
        BudgetLine(2, 200, "GBP", 0, 0, "ok"),
        BudgetLine(5, 1000, "GBP", 999, 99, "ok"),
    ]


def test_currency_mismatch_line() -> None:
    (line,) = budget_lines({1: (1000, "EUR")}, {1: 900}, "GBP")
    assert line.status == "currency_mismatch"
    assert line.percent is None
    assert line.spent == 900
