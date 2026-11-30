"""The database, not just `Category.clean()`, keeps a child's is_spend equal to its parent's.

Spend by category adds up to total spend only if a branch is all spend or all not spend.
Writes that skip `clean()` must fail at the database, while the admin's branch flip, which
changes parent and children together, must still work.
"""

import psycopg
import pytest
from django.core.exceptions import ValidationError
from django.db import IntegrityError, OperationalError, connection, transaction

from ledger.models import Category
from ledger.services.categories import set_branch_is_spend

pytestmark = pytest.mark.django_db

MISMATCH = "same is_spend"


@pytest.fixture
def tree() -> tuple[Category, Category]:
    top = Category.objects.create(name="Spend Top", is_spend=True)
    child = Category.objects.create(name="Spend Child", parent=top, is_spend=True)
    return top, child


def test_creating_a_child_that_disagrees_fails(tree: tuple[Category, Category]) -> None:
    top, _ = tree
    with pytest.raises(IntegrityError, match=MISMATCH), transaction.atomic():
        Category.objects.create(name="Spend Odd", parent=top, is_spend=False)
    assert not Category.objects.filter(name="Spend Odd").exists()


def test_flipping_only_a_child_fails(tree: tuple[Category, Category]) -> None:
    _, child = tree
    with pytest.raises(IntegrityError, match=MISMATCH), transaction.atomic():
        Category.objects.filter(pk=child.pk).update(is_spend=False)
    assert Category.objects.get(pk=child.pk).is_spend is True


def test_flipping_only_a_parent_fails(tree: tuple[Category, Category]) -> None:
    top, _ = tree
    top.is_spend = False
    with pytest.raises(IntegrityError, match=MISMATCH), transaction.atomic():
        top.save(update_fields=["is_spend"])
    assert Category.objects.get(pk=top.pk).is_spend is True


def test_moving_a_child_under_a_parent_that_disagrees_fails(
    tree: tuple[Category, Category],
) -> None:
    _, child = tree
    other = Category.objects.create(name="Spend Not", is_spend=False)
    with pytest.raises(IntegrityError, match=MISMATCH), transaction.atomic():
        Category.objects.filter(pk=child.pk).update(parent=other)
    assert Category.objects.get(pk=child.pk).parent_id != other.pk


def test_agreeing_writes_still_work(tree: tuple[Category, Category]) -> None:
    top, child = tree
    other = Category.objects.create(name="Spend Not", is_spend=False)
    Category.objects.create(name="Spend Not Child", parent=other, is_spend=False)
    # Detach, flip the now top-level category, and move it under a parent that agrees.
    Category.objects.filter(pk=child.pk).update(parent=None)
    Category.objects.filter(pk=child.pk).update(is_spend=False)
    Category.objects.filter(pk=child.pk).update(parent=other)
    # A childless top-level category flips on its own.
    Category.objects.filter(pk=top.pk).update(is_spend=False, name="Spend Top Renamed")
    assert Category.objects.get(pk=top.pk).is_spend is False


def test_the_branch_flip_still_works(tree: tuple[Category, Category]) -> None:
    top, child = tree
    sibling = Category.objects.create(name="Spend Sibling", parent=top, is_spend=True)
    assert set_branch_is_spend([top.pk], is_spend=False) == 1
    flipped = Category.objects.filter(pk__in=[top.pk, child.pk, sibling.pk])
    assert set(flipped.values_list("is_spend", flat=True)) == {False}


def test_the_branch_flip_flips_a_seeded_branch() -> None:
    parent = Category.objects.get(name="Transfers", parent=None)
    assert parent.children.exists()
    set_branch_is_spend([parent.pk], is_spend=True)
    parent = Category.objects.get(pk=parent.pk)
    assert parent.is_spend is True
    children = list(parent.children.all())
    assert children
    for category in [parent, *children]:
        assert category.is_spend is True
        category.full_clean()


def test_a_child_stands_for_its_whole_branch(tree: tuple[Category, Category]) -> None:
    # Children inherit is_spend, so flipping one alone would break the rule. Picking a
    # child flips its parent's branch instead, and counts it once alongside the parent.
    top, child = tree
    sibling = Category.objects.create(name="Spend Sibling", parent=top, is_spend=True)
    other = Category.objects.create(name="Spend Other", is_spend=True)
    assert set_branch_is_spend([child.pk, top.pk], is_spend=False) == 1
    flipped = Category.objects.filter(pk__in=[top.pk, child.pk, sibling.pk])
    assert set(flipped.values_list("is_spend", flat=True)) == {False}
    assert Category.objects.get(pk=other.pk).is_spend is True


def test_two_branches_flip_together(tree: tuple[Category, Category]) -> None:
    top, child = tree
    other = Category.objects.create(name="Spend Other", is_spend=True)
    other_child = Category.objects.create(name="Spend Other Child", parent=other, is_spend=True)
    assert set_branch_is_spend([child.pk, other.pk], is_spend=False) == 2
    flipped = Category.objects.filter(pk__in=[top.pk, child.pk, other.pk, other_child.pk])
    assert set(flipped.values_list("is_spend", flat=True)) == {False}


def test_a_third_level_selection_is_refused_and_nothing_flips() -> None:
    # The triggers stop new third-level rows, but older ones can still be there. Its
    # parent isn't a branch top, so flipping "its branch" would flip the wrong rows.
    # The trigger goes off first: ALTER TABLE refuses while deferred checks are pending.
    with connection.cursor() as cur:
        cur.execute("ALTER TABLE ledger_category DISABLE TRIGGER category_two_levels")
    top = Category.objects.create(name="Spend Top", is_spend=True)
    child = Category.objects.create(name="Spend Child", parent=top, is_spend=True)
    grandchild = Category.objects.create(name="Spend Grandchild", parent=child, is_spend=True)
    other = Category.objects.create(name="Spend Other", is_spend=True)

    with pytest.raises(ValidationError, match=r"Spend Grandchild.*category_check"):
        set_branch_is_spend([other.pk, grandchild.pk], is_spend=False)

    rows = Category.objects.filter(pk__in=[top.pk, child.pk, grandchild.pk, other.pk])
    assert set(rows.values_list("is_spend", flat=True)) == {True}


@pytest.fixture
def deep_tree() -> tuple[Category, Category, Category]:
    """A T -> C -> G tree, as rows from before the two-level trigger can still be."""
    with connection.cursor() as cur:
        cur.execute("ALTER TABLE ledger_category DISABLE TRIGGER category_two_levels")
    top = Category.objects.create(name="Deep Top", is_spend=True)
    child = Category.objects.create(name="Deep Child", parent=top, is_spend=True)
    grandchild = Category.objects.create(name="Deep Grandchild", parent=child, is_spend=True)
    return top, child, grandchild


@pytest.mark.parametrize("selected", ["top", "child"])
def test_a_branch_holding_a_third_level_row_is_refused_and_nothing_flips(
    deep_tree: tuple[Category, Category, Category], selected: str
) -> None:
    # Selecting T or C both resolve to T's branch, whose UPDATE would miss G and leave C's
    # children disagreeing. The trigger would raise an IntegrityError; refuse up front.
    top, child, grandchild = deep_tree
    other = Category.objects.create(name="Deep Other", is_spend=True)
    pick = top if selected == "top" else child

    with pytest.raises(ValidationError, match=r'"Deep Top".*category_check'):
        set_branch_is_spend([other.pk, pick.pk], is_spend=False)

    rows = Category.objects.filter(pk__in=[top.pk, child.pk, grandchild.pk, other.pk])
    assert set(rows.values_list("is_spend", flat=True)) == {True}


def test_the_refusal_reads_right_for_one_category(
    deep_tree: tuple[Category, Category, Category],
) -> None:
    top, _, grandchild = deep_tree
    with pytest.raises(ValidationError) as one:
        set_branch_is_spend([grandchild.pk], is_spend=False)
    assert 'of "Deep Grandchild": it sits below' in one.value.messages[0]
    with pytest.raises(ValidationError) as branch:
        set_branch_is_spend([top.pk], is_spend=False)
    assert 'branch of "Deep Top": it holds a category' in branch.value.messages[0]


def test_the_refusal_reads_right_for_several_categories(
    deep_tree: tuple[Category, Category, Category],
) -> None:
    top, _, grandchild = deep_tree
    other_top = Category.objects.create(name="Deep Top Two", is_spend=True)
    other_child = Category.objects.create(name="Deep Child Two", parent=other_top, is_spend=True)
    other_deep = Category.objects.create(
        name="Deep Grandchild Two", parent=other_child, is_spend=True
    )

    with pytest.raises(ValidationError) as deep:
        set_branch_is_spend([grandchild.pk, other_deep.pk], is_spend=False)
    assert '"Deep Grandchild", "Deep Grandchild Two": they sit below' in deep.value.messages[0]

    with pytest.raises(ValidationError) as branches:
        set_branch_is_spend([top.pk, other_top.pk], is_spend=False)
    message = branches.value.messages[0]
    assert 'branches of "Deep Top", "Deep Top Two": they hold categories' in message


def test_a_deferred_check_lets_a_branch_flip_in_steps(tree: tuple[Category, Category]) -> None:
    top, child = tree
    with transaction.atomic():
        with connection.cursor() as cur:
            cur.execute("SET CONSTRAINTS category_same_is_spend DEFERRED")
        Category.objects.filter(pk=child.pk).update(is_spend=False)
        Category.objects.filter(pk=top.pk).update(is_spend=False)
        with connection.cursor() as cur:
            cur.execute("SET CONSTRAINTS category_same_is_spend IMMEDIATE")
    assert Category.objects.get(pk=child.pk).is_spend is False


def test_a_deferred_check_still_refuses_a_half_flipped_branch(
    tree: tuple[Category, Category],
) -> None:
    _, child = tree
    with pytest.raises(IntegrityError, match=MISMATCH), transaction.atomic():
        with connection.cursor() as cur:
            cur.execute("SET CONSTRAINTS category_same_is_spend DEFERRED")
        Category.objects.filter(pk=child.pk).update(is_spend=False)
        with connection.cursor() as cur:
            cur.execute("SET CONSTRAINTS category_same_is_spend IMMEDIATE")
    assert Category.objects.get(pk=child.pk).is_spend is True


@pytest.mark.django_db(transaction=True)
def test_a_child_added_while_its_branch_flips_waits_and_is_refused() -> None:
    """One session flips branch B while another adds a spend child under it.

    The child's session can't see the uncommitted flip, so it must wait for it rather
    than pass its check against the old is_spend and leave a half-flipped branch.
    """
    b = Category.objects.create(name="Spend Race B", is_spend=True)
    s = connection.settings_dict
    other = psycopg.connect(
        dbname=s["NAME"], user=s["USER"], password=s["PASSWORD"], host=s["HOST"], port=s["PORT"]
    )
    try:
        other.execute(
            "UPDATE ledger_category SET is_spend = false WHERE id = %s OR parent_id = %s",
            [b.pk, b.pk],
        )
        with pytest.raises(OperationalError, match="lock timeout"), transaction.atomic():
            with connection.cursor() as cur:
                cur.execute("SET LOCAL lock_timeout = '300ms'")
            Category.objects.create(name="Spend Race C", parent=b, is_spend=True)
        other.commit()
        with pytest.raises(IntegrityError, match=MISMATCH), transaction.atomic():
            Category.objects.create(name="Spend Race C", parent=b, is_spend=True)
    finally:
        other.close()
    assert not Category.objects.filter(name="Spend Race C").exists()
