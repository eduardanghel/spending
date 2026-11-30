"""Use cases on the category tree: checking it, and flipping a branch's is_spend."""

from collections.abc import Collection

from django.db import transaction
from django.db.models import Q

from ledger.models import Category
from ledger.selectors import CategoryTreeProblems, category_tree_problems


def check_category_tree() -> CategoryTreeProblems:
    """Count the categories that break the tree rules. Reads only; `category_check` runs it."""
    return category_tree_problems()


def set_branch_is_spend(category_ids: Collection[int], *, is_spend: bool) -> int:
    """Flip whole branches to `is_spend` and return how many branches that was.

    Children inherit is_spend from their parent, so a child's id stands for its parent's
    branch. `Category.clean()` and the database (migration 0014) refuse a half-flipped
    branch, so the flip is one UPDATE: the trigger checks once the statement is done, when
    every branch agrees with itself. The rows are locked first, in id order, which also
    makes a child added meanwhile wait: the trigger locks its parent before checking it.
    """
    selected = Category.objects.filter(id__in=category_ids)
    top_ids = {parent or pk for pk, parent in selected.values_list("id", "parent_id")}
    with transaction.atomic():
        branch = Category.objects.filter(Q(id__in=top_ids) | Q(parent_id__in=top_ids))
        # Evaluated only to take the row locks; the rows themselves aren't needed.
        list(branch.select_for_update().order_by("id").values_list("id", flat=True))
        branch.update(is_spend=is_spend)
    return len(top_ids)
