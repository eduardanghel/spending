"""Use cases on the category tree: checking it, and flipping a branch's is_spend."""

from collections.abc import Collection

from django.core.exceptions import ValidationError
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

    The tree is two levels, but rows from before the triggers can sit a level deeper.
    A selected one would put a middle category in place of its branch top, so the whole
    selection is refused with a ValidationError naming it, and nothing changes. The
    parents are read inside the transaction, so they're no older than the flip. They
    aren't locked on their own: a second lock pass could deadlock two flips, and the
    trigger already refuses an update a move in between would leave half-flipped.
    """
    with transaction.atomic():
        selected = Category.objects.filter(id__in=category_ids).values_list(
            "id", "parent_id", "parent__parent_id", "name"
        )
        rows = list(selected)
        deep = sorted(name for _, _, grandparent, name in rows if grandparent is not None)
        if deep:
            names = ", ".join(f'"{name}"' for name in deep)
            raise ValidationError(
                f"Can't flip the branch of {names}: it sits below a second-level category. "
                "Run `manage.py category_check` and fix the tree first."
            )
        top_ids = {parent or pk for pk, parent, _, _ in rows}
        branch = Category.objects.filter(Q(id__in=top_ids) | Q(parent_id__in=top_ids))
        # Evaluated only to take the row locks; the rows themselves aren't needed.
        list(branch.select_for_update().order_by("id").values_list("id", flat=True))
        branch.update(is_spend=is_spend)
    return len(top_ids)
