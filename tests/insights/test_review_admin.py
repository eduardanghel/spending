"""The review inbox admin page and the category branch action (spec S4.4)."""

import datetime as dt
from collections.abc import Callable
from decimal import Decimal
from typing import Any

import pytest
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.test import Client, override_settings
from django.urls import Resolver404, resolve

from connections.models import Account, Connection, Institution
from insights.models import Subscription
from ledger.models import Category, Rule, Transaction, TransferPair

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("admin_urls")]

URL = "/admin/insights/review/"
MakeTxn = Callable[..., Transaction]


@pytest.fixture
def admin_urls() -> Any:
    with override_settings(ROOT_URLCONF="tests.urlconfs.admin"):
        yield


@pytest.fixture
def staff(client: Client) -> Client:
    user = get_user_model().objects.create_superuser("staff", "staff@example.com", "pw")
    client.force_login(user)
    return client


def _cat(name: str, parent: Category | None = None) -> Category:
    return Category.objects.get_or_create(name=name, parent=parent)[0]


def _category_row(make_txn: MakeTxn, **kw: Any) -> Transaction:
    fields: dict[str, Any] = {
        "merchant": "Corner Grocer",
        "flow_kind": "spend",
        "amount": -12345,
        "booked_on": dt.date(2026, 11, 9),
        "category_review": True,
        "category_suggestion": _cat("Groceries"),
        "category_confidence": Decimal("0.400"),
    }
    fields.update(kw)
    return make_txn(**fields)


def _sub(**kw: Any) -> Subscription:
    fields: dict[str, Any] = {
        "merchant": "streamco",
        "interval_days": 30,
        "typical_amount": 999,
        "currency": "GBP",
        "last_seen": dt.date(2026, 11, 5),
        "status": Subscription.Status.NEW,
    }
    fields.update(kw)
    return Subscription.objects.create(**fields)


def _other_account() -> Account:
    inst = Institution.objects.create(name="Other Bank", country="GB", connector_type="manual")
    conn = Connection.objects.create(institution=inst, status="active")
    return Account.objects.create(
        connection=conn, external_id="acc-2", name="Synthetic savings", type="savings",
        currency="GBP",
    )  # fmt: skip


def _messages(response: Any) -> list[str]:
    return [str(m) for m in response.context["messages"]]


def test_review_page_lists_items_escaped(staff: Client, make_txn: MakeTxn) -> None:
    row = _category_row(make_txn, merchant="<b>x</b>")
    _sub(merchant="streamco")
    response = staff.get(URL)
    assert response.status_code == 200
    body = response.content.decode()
    assert "&lt;b&gt;x&lt;/b&gt;" in body
    assert "<b>x</b>" not in body
    assert "-123.45" in body
    assert "Groceries" in body
    assert "0.400" in body
    assert "streamco" in body
    assert f'value="txn:{row.id}"' in body
    assert "for good" in body  # what Dismiss does is spelled out


def test_form_carries_csrf_token(staff: Client, make_txn: MakeTxn) -> None:
    _category_row(make_txn)
    body = staff.get(URL).content.decode()
    assert 'name="csrfmiddlewaretoken"' in body


def test_post_resolves_and_redirects(staff: Client, make_txn: MakeTxn) -> None:
    row = _category_row(make_txn)
    eating_out = _cat("Eating out")
    response = staff.post(
        URL, {"item_id": f"txn:{row.id}", "action": "set_category", "category": eating_out.id}
    )
    assert response.status_code in (302, 303)
    assert response["Location"] == URL
    row.refresh_from_db()
    assert row.category_id == eating_out.id
    assert row.category_review is False
    page = staff.get(URL)
    assert any("Resolved" in m for m in _messages(page))
    assert "Corner Grocer" not in " ".join(_messages(page))


def test_post_dismisses_subscription(staff: Client) -> None:
    sub = _sub()
    response = staff.post(URL, {"item_id": f"sub:{sub.id}", "action": "dismiss"})
    assert response.status_code in (302, 303)
    sub.refresh_from_db()
    assert sub.status == Subscription.Status.DISMISSED


def test_post_pairs_transfer(staff: Client, make_txn: MakeTxn) -> None:
    out = make_txn(
        amount=-10000, review_reason="transfer_ambiguous", needs_review=True, flow_kind="spend"
    )
    into = make_txn(account=_other_account(), amount=10000, flow_kind="income")
    staff.post(URL, {"item_id": f"txn:{out.id}", "action": "pair_with", "other_id": into.id})
    assert TransferPair.objects.filter(out_txn=out, in_txn=into).exists()


def test_stale_post_shows_message(staff: Client, make_txn: MakeTxn) -> None:
    row = _category_row(make_txn)
    row.category_review = False
    row.save(update_fields=["category_review"])
    guess = row.category_suggestion_id
    data = {"item_id": f"txn:{row.id}", "action": "set_category", "category": guess}
    response = staff.post(URL, data, follow=True)
    assert "That item was already resolved or no longer exists." in _messages(response)


def test_validation_error_post_shows_message(staff: Client, make_txn: MakeTxn) -> None:
    row = make_txn(
        amount=-10000, review_reason="transfer_ambiguous", needs_review=True, flow_kind="spend"
    )
    response = staff.post(
        URL, {"item_id": f"txn:{row.id}", "action": "pair_with", "other_id": row.id}, follow=True
    )
    assert "A transaction can't be paired with itself." in _messages(response)
    assert not TransferPair.objects.exists()


def test_set_kind_refuses_transfer(staff: Client, make_txn: MakeTxn) -> None:
    row = make_txn(
        amount=-10000, review_reason="transfer_unmatched", needs_review=True, flow_kind="spend"
    )
    response = staff.post(
        URL, {"item_id": f"txn:{row.id}", "action": "set_kind", "kind": "transfer"}, follow=True
    )
    row.refresh_from_db()
    assert row.needs_review is True
    assert _messages(response)


def _select(body: str, name: str) -> str:
    start = body.index(f'<select name="{name}"')
    return body[start : body.index("</select>", start)]


def test_selects_start_blank_and_are_required(staff: Client, make_txn: MakeTxn) -> None:
    # One stray click must not file a row (and teach a rule) or lock a kind.
    _category_row(make_txn, category_suggestion=None)
    make_txn(amount=-10000, review_reason="transfer_unmatched", needs_review=True)
    body = staff.get(URL).content.decode()
    for name in ("category", "kind"):
        select = _select(body, name)
        assert " required" in select.split(">", 1)[0]
        first = select.split("<option", 2)[1]
        assert first.startswith(' value="">')
        assert " selected" not in select


def test_category_select_preselects_suggestion(staff: Client, make_txn: MakeTxn) -> None:
    row = _category_row(make_txn)
    select = _select(staff.get(URL).content.decode(), "category")
    assert f'<option value="{row.category_suggestion_id}" selected>' in select


@pytest.mark.parametrize("data", [{}, {"category": ""}])
def test_set_category_without_choice_changes_nothing(
    staff: Client, make_txn: MakeTxn, data: dict[str, str]
) -> None:
    row = _category_row(make_txn)
    before = Transaction.objects.filter(id=row.id).values().get()
    response = staff.post(
        URL, {"item_id": f"txn:{row.id}", "action": "set_category", **data}, follow=True
    )
    assert "Give an id." in _messages(response)
    assert Transaction.objects.filter(id=row.id).values().get() == before
    assert not Rule.objects.exists()


@pytest.mark.parametrize("data", [{}, {"kind": ""}])
def test_set_kind_without_choice_changes_nothing(
    staff: Client, make_txn: MakeTxn, data: dict[str, str]
) -> None:
    row = make_txn(
        amount=-10000, review_reason="transfer_unmatched", needs_review=True, flow_kind="spend"
    )
    before = Transaction.objects.filter(id=row.id).values().get()
    response = staff.post(
        URL, {"item_id": f"txn:{row.id}", "action": "set_kind", **data}, follow=True
    )
    assert "Give a flow kind." in _messages(response)
    assert Transaction.objects.filter(id=row.id).values().get() == before


def test_next_page_link(staff: Client) -> None:
    for n in range(51):
        _sub(merchant=f"service {n}", last_seen=dt.date(2026, 1, 1) + dt.timedelta(days=n))
    body = staff.get(URL).content.decode()
    assert "Next page" in body
    oldest = Subscription.objects.get(merchant="service 0")
    assert f'value="sub:{oldest.id}"' not in body
    response = staff.get(URL, {"before": f"2026-01-02|sub:{oldest.id + 1}"})
    assert f'value="sub:{oldest.id}"' in response.content.decode()
    assert "Next page" not in response.content.decode()


def test_bad_cursor_shows_first_page(staff: Client) -> None:
    _sub()
    response = staff.get(URL, {"before": "nonsense"})
    assert response.status_code == 200
    assert "streamco" in response.content.decode()


def test_anonymous_is_sent_to_login(client: Client) -> None:
    response = client.get(URL)
    assert response.status_code == 302
    assert "/admin/login/" in response["Location"]


def test_staff_without_permission_is_refused(client: Client) -> None:
    user = get_user_model().objects.create_user("clerk", "c@example.com", "pw", is_staff=True)
    client.force_login(user)
    assert client.get(URL).status_code == 403
    user.user_permissions.add(
        Permission.objects.get(codename="change_subscription"),
        Permission.objects.get(codename="change_transaction"),
    )
    client.force_login(get_user_model().objects.get(pk=user.pk))
    assert client.get(URL).status_code == 200


def test_page_only_on_admin_role() -> None:
    assert resolve(URL, urlconf="tests.urlconfs.admin").url_name == "insights_review"
    with pytest.raises(Resolver404):
        resolve(URL, urlconf="tests.urlconfs.api")


def test_branch_action_flips_children(staff: Client) -> None:
    food = _cat("Test branch")
    grocer = _cat("Test grocer", food)
    cafe = _cat("Test cafe", food)
    other = _cat("Test other")
    response = staff.post(
        "/admin/ledger/category/",
        {"action": "mark_branch_not_spend", "_selected_action": [grocer.id, food.id]},
        follow=True,
    )
    assert response.status_code == 200
    for category in (food, grocer, cafe, other):
        category.refresh_from_db()
    assert (food.is_spend, grocer.is_spend, cafe.is_spend) == (False, False, False)
    assert other.is_spend is True
    assert any("1 branch" in m for m in _messages(response))
    staff.post(
        "/admin/ledger/category/",
        {"action": "mark_branch_spend", "_selected_action": [cafe.id]},
    )
    cafe.refresh_from_db()
    food.refresh_from_db()
    assert (food.is_spend, cafe.is_spend) == (True, True)
