"""Posting through the Django admin on staging, as Eddie's browser would.

The pages run in this process against the staging database, signed in as a temporary staff
user that is deleted afterwards. The live admin service sits behind IAP, which the job
can't pass, so this checks the same code without widening who reaches it.
"""

from collections.abc import Iterator
from contextlib import contextmanager
from typing import TYPE_CHECKING

from tests.acceptance.admin_forms import form_values
from tests.acceptance.insights_data import new_tag

if TYPE_CHECKING:
    from django.test import Client


@contextmanager
def admin_client() -> Iterator["Client"]:
    from django.contrib.auth import get_user_model
    from django.test import Client, override_settings

    user = get_user_model().objects.create_superuser(f"acceptance-admin-{new_tag()}")
    client = Client()
    try:
        with override_settings(
            ROOT_URLCONF="tests.acceptance.admin_urls", ALLOWED_HOSTS=["testserver"]
        ):
            client.force_login(user)
            yield client
    finally:
        client.logout()  # deletes the session row
        user.delete()  # and the admin's log entries with it


def open_form(client: "Client", url: str) -> dict[str, str]:
    """Open a change form and return what it would post untouched."""
    response = client.get(url)
    assert response.status_code == 200, f"opening {url} gave {response.status_code}"
    return form_values(response.content.decode())
