"""The category admin turns tree-rule breaks into form errors, not database errors."""

from typing import Any

import pytest
from django.contrib.auth import get_user_model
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
