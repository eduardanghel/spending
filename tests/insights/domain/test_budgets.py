from insights.domain.budgets import BudgetLine, budget_lines, percent, unbudgeted_spend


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


# Category tree for the unbudgeted tests: 1 is a parent of 11 and 12, 2 is top-level alone.
PARENTS: dict[int, int | None] = {1: None, 11: 1, 12: 1, 2: None}


def test_parent_unbudgeted_is_only_the_unbudgeted_childs_spend() -> None:
    # Rollup puts 11's 300 and 12's 200 into 1, plus 50 booked to 1 itself.
    spend: dict[int | None, int] = {1: 550, 11: 300, 12: 200}
    assert unbudgeted_spend(spend, PARENTS, budgeted={11}) == {1: 250}


def test_parent_with_all_spend_in_budgeted_children_has_no_line() -> None:
    spend: dict[int | None, int] = {1: 500, 11: 300, 12: 200}
    assert unbudgeted_spend(spend, PARENTS, budgeted={11, 12}) == {}
    assert unbudgeted_spend({1: 300, 11: 300}, PARENTS, budgeted={11}) == {}


def test_refund_leaving_budgeted_child_negative_does_not_hide_other_spend() -> None:
    # 11 was refunded more than it spent this month. 12's 400 is still unbudgeted spend.
    spend: dict[int | None, int] = {1: 100, 11: -300, 12: 400}
    assert unbudgeted_spend(spend, PARENTS, budgeted={11}) == {1: 400}


def test_refund_leaving_unbudgeted_child_negative_drops_the_line() -> None:
    spend: dict[int | None, int] = {1: 100, 11: 300, 12: -200}
    assert unbudgeted_spend(spend, PARENTS, budgeted={11}) == {}


def test_budgeted_parents_children_and_uncategorised_get_no_line() -> None:
    spend: dict[int | None, int] = {1: 500, 11: 300, 12: 200, 2: 70, None: 9}
    assert unbudgeted_spend(spend, PARENTS, budgeted={1}) == {2: 70}


def test_budgeted_child_outside_any_spend_still_leaves_parent_whole() -> None:
    spend: dict[int | None, int] = {1: 200, 12: 200}
    assert unbudgeted_spend(spend, PARENTS, budgeted={11}) == {1: 200}


def test_unknown_category_counts_as_top_level() -> None:
    # spend_by_category treats a category missing from `parents` as top-level.
    assert unbudgeted_spend({99: 40}, PARENTS, budgeted=set()) == {99: 40}
