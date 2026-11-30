"""The database, not just `Category.clean()`, keeps categories to two levels.

Category spend adds up to total spend only because a child's spend rolls into exactly
one top-level parent. A third level would break that silently, so writes that skip
`clean()` must fail at the database.
"""

import psycopg
import pytest
from django.db import IntegrityError, OperationalError, connection, transaction

from ledger.models import Category
from tests.factories import CategoryFactory

pytestmark = pytest.mark.django_db


@pytest.fixture
def tree() -> tuple[Category, Category]:
    top = CategoryFactory.create(name="Depth Top")
    child = CategoryFactory.create(name="Depth Child", parent=top)
    return top, child


def test_create_under_a_child_fails(tree: tuple[Category, Category]) -> None:
    _, child = tree
    with pytest.raises(IntegrityError, match="two levels"), transaction.atomic():
        CategoryFactory.create(name="Depth Grandchild", parent=child)
    assert not Category.objects.filter(name="Depth Grandchild").exists()


def test_save_moving_a_category_under_a_child_fails(tree: tuple[Category, Category]) -> None:
    _, child = tree
    other = CategoryFactory.create(name="Depth Other")
    other.parent = child
    with pytest.raises(IntegrityError, match="two levels"), transaction.atomic():
        other.save()
    assert Category.objects.get(pk=other.pk).parent_id is None


def test_queryset_update_under_a_child_fails(tree: tuple[Category, Category]) -> None:
    _, child = tree
    other = CategoryFactory.create(name="Depth Other")
    with pytest.raises(IntegrityError, match="two levels"), transaction.atomic():
        Category.objects.filter(pk=other.pk).update(parent=child)
    assert Category.objects.get(pk=other.pk).parent_id is None


def test_giving_a_parent_to_a_category_with_children_fails(
    tree: tuple[Category, Category],
) -> None:
    top, _ = tree
    other = CategoryFactory.create(name="Depth Living")
    with pytest.raises(IntegrityError, match="two levels"), transaction.atomic():
        Category.objects.filter(pk=top.pk).update(parent=other)
    assert Category.objects.get(pk=top.pk).parent_id is None


def test_two_levels_still_allowed(tree: tuple[Category, Category]) -> None:
    top, child = tree
    sibling = CategoryFactory.create(name="Depth Sibling", parent=top)
    other = CategoryFactory.create(name="Depth Other")
    # Moving a leaf to another top-level parent, renaming, and detaching are all fine.
    Category.objects.filter(pk=child.pk).update(parent=other)
    Category.objects.filter(pk=child.pk).update(name="Depth Renamed")
    Category.objects.filter(pk=sibling.pk).update(parent=None)
    # A former parent whose children have moved away may itself become a child.
    Category.objects.filter(pk=top.pk).update(parent=other)
    assert Category.objects.get(pk=top.pk).parent_id == other.pk


def test_updating_a_parent_with_children_without_moving_it_is_fine(
    tree: tuple[Category, Category],
) -> None:
    top, _ = tree
    Category.objects.filter(pk=top.pk).update(name="Depth Top Renamed", is_spend=True)
    assert Category.objects.get(pk=top.pk).name == "Depth Top Renamed"


@pytest.mark.django_db(transaction=True)
def test_a_concurrent_child_and_move_cannot_build_a_third_level() -> None:
    """One session adds a child under B while another moves B under A.

    Neither sees the other's uncommitted row, so the move must wait for the child's
    transaction rather than pass its check and commit a three-level chain.
    """
    a = CategoryFactory.create(name="Depth Race A")
    b = CategoryFactory.create(name="Depth Race B")
    s = connection.settings_dict
    other = psycopg.connect(
        dbname=s["NAME"], user=s["USER"], password=s["PASSWORD"], host=s["HOST"], port=s["PORT"]
    )
    try:
        other.execute(
            "INSERT INTO ledger_category (name, parent_id, is_spend) VALUES (%s, %s, true)",
            ["Depth Race C", b.pk],
        )
        with pytest.raises(OperationalError, match="lock timeout"), transaction.atomic():
            with connection.cursor() as cur:
                cur.execute("SET LOCAL lock_timeout = '300ms'")
            Category.objects.filter(pk=b.pk).update(parent=a)
        other.commit()
        with pytest.raises(IntegrityError, match="two levels"), transaction.atomic():
            Category.objects.filter(pk=b.pk).update(parent=a)
    finally:
        other.close()
    assert Category.objects.get(pk=b.pk).parent_id is None


@pytest.mark.django_db(transaction=True)
def test_a_child_added_while_its_parent_moves_waits_and_is_refused() -> None:
    a = CategoryFactory.create(name="Depth Race A")
    b = CategoryFactory.create(name="Depth Race B")
    s = connection.settings_dict
    other = psycopg.connect(
        dbname=s["NAME"], user=s["USER"], password=s["PASSWORD"], host=s["HOST"], port=s["PORT"]
    )
    try:
        other.execute("UPDATE ledger_category SET parent_id = %s WHERE id = %s", [a.pk, b.pk])
        with pytest.raises(OperationalError, match="lock timeout"), transaction.atomic():
            with connection.cursor() as cur:
                cur.execute("SET LOCAL lock_timeout = '300ms'")
            CategoryFactory.create(name="Depth Race C", parent=b)
        other.commit()
        with pytest.raises(IntegrityError, match="two levels"), transaction.atomic():
            CategoryFactory.create(name="Depth Race C", parent=b)
    finally:
        other.close()
    assert not Category.objects.filter(name="Depth Race C").exists()
