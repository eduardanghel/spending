"""Use cases on the category tree: checking it, and flipping a branch's is_spend."""

from ledger.selectors import CategoryTreeProblems, category_tree_problems


def check_category_tree() -> CategoryTreeProblems:
    """Count the categories that break the tree rules. Reads only; `category_check` runs it."""
    return category_tree_problems()
