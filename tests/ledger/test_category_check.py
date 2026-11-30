"""`manage.py category_check` reports rows that break the category tree rules, as counts.

The triggers from 0012 and 0014 stop new breaks, but don't look at rows written before
them. The tests switch the triggers off inside their transaction to build such rows.
"""

from io import StringIO

import pytest
from django.core.management import CommandError, call_command
from django.db import connection

from ledger.models import Category
from ledger.selectors import CategoryTreeProblems, category_tree_problems
from ledger.services.categories import check_category_tree

pytestmark = pytest.mark.django_db


@pytest.fixture
def no_triggers() -> None:
    # ALTER TABLE is transactional, so the test's rollback switches them back on.
    with connection.cursor() as cur:
        cur.execute("ALTER TABLE ledger_category DISABLE TRIGGER category_two_levels")
        cur.execute("ALTER TABLE ledger_category DISABLE TRIGGER category_same_is_spend")


def test_a_clean_tree_reports_nothing() -> None:
    out = StringIO()
    call_command("category_check", stdout=out)
    assert category_tree_problems() == CategoryTreeProblems(third_level=0, is_spend_mismatch=0)
    assert out.getvalue().splitlines() == ["third_level=0 is_spend_mismatch=0"]


@pytest.mark.usefixtures("no_triggers")
def test_breaks_are_counted_and_fail_the_command() -> None:
    top = Category.objects.create(name="Check Top", is_spend=True)
    child = Category.objects.create(name="Check Child", parent=top, is_spend=True)
    Category.objects.create(name="Check Grandchild", parent=child, is_spend=True)
    Category.objects.create(name="Check Odd", parent=top, is_spend=False)
    Category.objects.create(name="Check Odd Too", parent=top, is_spend=False)

    assert category_tree_problems() == CategoryTreeProblems(third_level=1, is_spend_mismatch=2)
    out = StringIO()
    with pytest.raises(CommandError, match="1 third-level, 2 is_spend mismatch"):
        call_command("category_check", stdout=out)
    assert out.getvalue().splitlines() == ["third_level=1 is_spend_mismatch=2"]


@pytest.mark.usefixtures("no_triggers")
def test_the_service_counts_a_seeded_bad_tree() -> None:
    top = Category.objects.create(name="Service Top", is_spend=True)
    child = Category.objects.create(name="Service Child", parent=top, is_spend=True)
    grandchild = Category.objects.create(name="Service Grandchild", parent=child, is_spend=False)
    Category.objects.create(name="Service Great", parent=grandchild, is_spend=False)
    Category.objects.create(name="Service Odd", parent=top, is_spend=False)

    # Both deeper rows are third level or below. The grandchild and the odd child
    # disagree with their parents; the great-grandchild agrees with its own.
    assert check_category_tree() == CategoryTreeProblems(third_level=2, is_spend_mismatch=2)
