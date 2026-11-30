"""The category admin turns tree-rule breaks into form errors, not database errors."""

from typing import Any

import pytest
from django.contrib.auth import get_user_model
from django.contrib.messages import get_messages
from django.db import connection
from django.test import Client, override_settings

from ledger.models import Category

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def admin_urls() -> Any:
    with override_settings(ROOT_URLCONF="tests.urlconfs.admin"):
        yield


@pytest.fixture
def staff(client: Client) -> Client:
    user = get_user_model().objects.create_superuser("staff", "staff@example.com", "pw")
    client.force_login(user)
    return client


def test_giving_a_parent_to_a_category_with_children_is_a_form_error(staff: Client) -> None:
    top = Category.objects.create(name="Admin Top")
    Category.objects.create(name="Admin Child", parent=top)
    other = Category.objects.create(name="Admin Other")

    response = staff.post(
        f"/admin/ledger/category/{top.pk}/change/",
        {"name": top.name, "parent": other.pk, "is_spend": "on"},
    )

    assert response.status_code == 200
    errors = response.context["adminform"].form.errors
    assert errors == {"parent": ["A category with children can't have a parent."]}
    top.refresh_from_db()
    assert top.parent_id is None


def test_a_childless_category_can_still_be_given_a_parent(staff: Client) -> None:
    leaf = Category.objects.create(name="Admin Leaf")
    other = Category.objects.create(name="Admin Other")

    response = staff.post(
        f"/admin/ledger/category/{leaf.pk}/change/",
        {"name": leaf.name, "parent": other.pk, "is_spend": "on"},
    )

    assert response.status_code == 302
    leaf.refresh_from_db()
    assert leaf.parent_id == other.pk


def test_flipping_through_a_third_level_category_is_an_admin_message(staff: Client) -> None:
    with connection.cursor() as cur:
        cur.execute("ALTER TABLE ledger_category DISABLE TRIGGER category_two_levels")
    top = Category.objects.create(name="Admin Flip Top", is_spend=True)
    child = Category.objects.create(name="Admin Flip Child", parent=top, is_spend=True)
    deep = Category.objects.create(name="Admin Flip Deep", parent=child, is_spend=True)

    response = staff.post(
        "/admin/ledger/category/",
        {"action": "mark_branch_not_spend", "_selected_action": [deep.pk]},
        follow=True,
    )

    assert response.status_code == 200
    messages = [(m.level_tag, str(m)) for m in get_messages(response.wsgi_request)]
    assert len(messages) == 1
    level, text = messages[0]
    assert level == "error"
    assert "Admin Flip Deep" in text and "category_check" in text
    rows = Category.objects.filter(pk__in=[top.pk, child.pk, deep.pk])
    assert set(rows.values_list("is_spend", flat=True)) == {True}


def test_flipping_a_branch_that_holds_a_third_level_row_is_an_admin_message(
    staff: Client,
) -> None:
    with connection.cursor() as cur:
        cur.execute("ALTER TABLE ledger_category DISABLE TRIGGER category_two_levels")
    top = Category.objects.create(name="Admin Flip Top", is_spend=True)
    child = Category.objects.create(name="Admin Flip Child", parent=top, is_spend=True)
    deep = Category.objects.create(name="Admin Flip Deep", parent=child, is_spend=True)

    response = staff.post(
        "/admin/ledger/category/",
        {"action": "mark_branch_not_spend", "_selected_action": [top.pk]},
        follow=True,
    )

    assert response.status_code == 200
    messages = [(m.level_tag, str(m)) for m in get_messages(response.wsgi_request)]
    assert len(messages) == 1
    level, text = messages[0]
    assert level == "error"
    assert "Admin Flip Top" in text and "category_check" in text
    rows = Category.objects.filter(pk__in=[top.pk, child.pk, deep.pk])
    assert set(rows.values_list("is_spend", flat=True)) == {True}
