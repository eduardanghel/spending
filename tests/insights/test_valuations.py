import datetime as dt

import pytest
from django.contrib.auth import get_user_model
from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.test import Client, override_settings
from django.utils import timezone

from connections.models import Account, BalanceSnapshot, Connection, ConnectorType, Institution
from insights.models import ManualValuation
from insights.services.valuations import (
    add_valuation,
    queue_valuation_reminders,
    snapshot_valuations,
)
from insights.stages import ValuationRemindersTask, ValuationsStage
from ledger.pipeline import StageContext
from notify.models import Notification

pytestmark = pytest.mark.django_db

ADD_URL = "/admin/insights/manualvaluation/add/"
LIST_URL = "/admin/insights/manualvaluation/"
DAY = dt.date(2026, 10, 31)


def _account(connector_type: str, name: str, currency: str = "GBP") -> Account:
    institution = Institution.objects.create(name=name, country="GB", connector_type=connector_type)
    connection = Connection.objects.create(institution=institution, status="active")
    return Account.objects.create(
        connection=connection,
        external_id=f"ext-{name}",
        name=f"{name} pot",
        type="pension",
        currency=currency,
    )


@pytest.fixture
def manual() -> Account:
    return _account(ConnectorType.MANUAL, "Synthetic Pension")


@pytest.fixture
def provider() -> Account:
    return _account(ConnectorType.BANKSYNC, "Synthetic Bank")


@pytest.fixture
def staff(client: Client) -> Client:
    user = get_user_model().objects.create_superuser("staff", "staff@example.com", "pw")
    client.force_login(user)
    return client


def _rows() -> list[tuple[object, ...]]:
    return list(
        BalanceSnapshot.objects.order_by("account_id", "as_of").values_list(
            "account_id", "as_of", "amount", "currency", "amount_reporting", "reporting_currency"
        )
    )


def _post(
    account: Account, as_of: dt.date = DAY, currency: str = "GBP", amount: int = 1234567
) -> dict[str, object]:
    return {
        "account": account.pk,
        "as_of": as_of.isoformat(),
        "amount": amount,
        "currency": currency,
    }


def test_clean_refuses_provider_account(provider: Account) -> None:
    v = ManualValuation(account=provider, as_of=DAY, amount=100, currency="GBP")
    with pytest.raises(ValidationError) as exc:
        v.clean()
    assert "account" in exc.value.message_dict


def test_clean_refuses_file_account() -> None:
    account = _account(ConnectorType.FILE, "Statement Bank")
    v = ManualValuation(account=account, as_of=DAY, amount=100, currency="GBP")
    with pytest.raises(ValidationError) as exc:
        v.clean()
    assert "account" in exc.value.message_dict


def test_clean_refuses_other_currency(manual: Account) -> None:
    v = ManualValuation(account=manual, as_of=DAY, amount=100, currency="EUR")
    with pytest.raises(ValidationError) as exc:
        v.clean()
    assert "currency" in exc.value.message_dict
    assert "100" not in str(exc.value)


def test_clean_accepts_matching_manual(manual: Account) -> None:
    ManualValuation(account=manual, as_of=DAY, amount=100, currency="GBP").clean()


def test_clean_without_account_is_quiet() -> None:
    ManualValuation(as_of=DAY, amount=100, currency="GBP").clean()


@override_settings(REPORTING_CURRENCY="GBP")
def test_admin_add_writes_snapshot(staff: Client, manual: Account) -> None:
    response = staff.post(ADD_URL, _post(manual))
    assert response.status_code == 302
    assert _rows() == [(manual.pk, DAY, 1234567, "GBP", 1234567, "GBP")]


def test_admin_rejects_currency_mismatch(staff: Client, manual: Account) -> None:
    response = staff.post(ADD_URL, _post(manual, currency="EUR"))
    assert response.status_code == 200
    assert response.context["adminform"].form.errors
    assert not ManualValuation.objects.exists()
    assert not BalanceSnapshot.objects.exists()


def test_admin_rejects_provider_account(staff: Client, provider: Account) -> None:
    response = staff.post(ADD_URL, _post(provider))
    assert response.status_code == 200
    assert not ManualValuation.objects.exists()
    assert not BalanceSnapshot.objects.exists()


def test_admin_delete_removes_snapshot(staff: Client, manual: Account) -> None:
    staff.post(ADD_URL, _post(manual))
    v = ManualValuation.objects.get()
    response = staff.post(f"/admin/insights/manualvaluation/{v.pk}/delete/", {"post": "yes"})
    assert response.status_code == 302
    assert not ManualValuation.objects.exists()
    assert not BalanceSnapshot.objects.exists()


def test_admin_bulk_delete_removes_snapshots(staff: Client, manual: Account) -> None:
    staff.post(ADD_URL, _post(manual))
    staff.post(ADD_URL, _post(manual, as_of=dt.date(2026, 9, 30), amount=1000))
    assert BalanceSnapshot.objects.count() == 2
    ids = list(ManualValuation.objects.values_list("pk", flat=True))
    response = staff.post(
        LIST_URL, {"action": "delete_selected", "_selected_action": ids, "post": "yes"}
    )
    assert response.status_code == 302
    assert not ManualValuation.objects.exists()
    assert not BalanceSnapshot.objects.exists()


def test_admin_edit_as_of_moves_snapshot(staff: Client, manual: Account) -> None:
    staff.post(ADD_URL, _post(manual))
    v = ManualValuation.objects.get()
    new_day = dt.date(2026, 11, 30)
    response = staff.post(f"/admin/insights/manualvaluation/{v.pk}/change/", _post(manual, new_day))
    assert response.status_code == 302
    assert [r[1] for r in _rows()] == [new_day]


def test_admin_moving_valuation_to_other_account_cleans_old(staff: Client, manual: Account) -> None:
    other = _account(ConnectorType.MANUAL, "Other Pension")
    staff.post(ADD_URL, _post(manual))
    v = ManualValuation.objects.get()
    staff.post(f"/admin/insights/manualvaluation/{v.pk}/change/", _post(other))
    assert [r[0] for r in _rows()] == [other.pk]


def test_provider_snapshots_untouched(provider: Account) -> None:
    BalanceSnapshot.objects.create(
        account=provider, as_of=DAY, amount=5, currency="GBP", amount_reporting=5,
        reporting_currency="GBP",
    )  # fmt: skip
    # Bypasses clean, as a script or a bad import might.
    ManualValuation.objects.create(account=provider, as_of=DAY, amount=999, currency="GBP")
    before = _rows()
    assert snapshot_valuations() == {"snapshots": 0, "removed": 0}
    assert snapshot_valuations([provider.pk]) == {"snapshots": 0, "removed": 0}
    assert _rows() == before


@override_settings(REPORTING_CURRENCY="GBP")
def test_snapshot_valuations_is_idempotent(manual: Account) -> None:
    ManualValuation.objects.create(account=manual, as_of=DAY, amount=1234567, currency="GBP")
    ManualValuation.objects.create(
        account=manual, as_of=dt.date(2026, 9, 30), amount=1000000, currency="GBP"
    )
    assert snapshot_valuations() == {"snapshots": 2, "removed": 0}
    first = _rows()
    assert len(first) == 2
    assert snapshot_valuations() == {"snapshots": 2, "removed": 0}
    assert _rows() == first


def test_stale_manual_snapshot_is_removed(manual: Account) -> None:
    BalanceSnapshot.objects.create(account=manual, as_of=DAY, amount=1, currency="GBP")
    assert snapshot_valuations() == {"snapshots": 0, "removed": 1}
    assert not BalanceSnapshot.objects.exists()


def test_account_ids_scope_limits_work(manual: Account) -> None:
    other = _account(ConnectorType.MANUAL, "Other Pension")
    BalanceSnapshot.objects.create(account=other, as_of=DAY, amount=1, currency="GBP")
    assert snapshot_valuations([manual.pk]) == {"snapshots": 0, "removed": 0}
    assert BalanceSnapshot.objects.count() == 1


NOV_1 = dt.date(2026, 11, 1)


def _keys() -> list[str]:
    return sorted(Notification.objects.values_list("dedupe_key", flat=True))


def test_reminder_queues_one_per_manual_account_without_a_valuation_this_month(
    manual: Account, provider: Account
) -> None:
    other = _account(ConnectorType.MANUAL, "Synthetic Two")
    assert queue_valuation_reminders(today=NOV_1) == 2
    assert _keys() == sorted(
        [f"valuation_reminder:{manual.id}:2026-11", f"valuation_reminder:{other.id}:2026-11"]
    )
    note = Notification.objects.get(dedupe_key=f"valuation_reminder:{manual.id}:2026-11")
    assert note.type == Notification.Type.PENSION_REMINDER
    assert note.payload == {"account_id": manual.id, "month": "2026-11"}


def test_reminder_is_idempotent(manual: Account) -> None:
    assert queue_valuation_reminders(today=NOV_1) == 1
    assert queue_valuation_reminders(today=dt.date(2026, 11, 20)) == 0
    assert Notification.objects.count() == 1


def test_reminder_skips_accounts_valued_this_month_but_not_last_month(manual: Account) -> None:
    other = _account(ConnectorType.MANUAL, "Synthetic Two")
    ManualValuation.objects.create(account=manual, as_of=NOV_1, amount=100, currency="GBP")
    ManualValuation.objects.create(
        account=other, as_of=dt.date(2026, 10, 31), amount=100, currency="GBP"
    )
    assert queue_valuation_reminders(today=NOV_1) == 1
    assert _keys() == [f"valuation_reminder:{other.id}:2026-11"]


def test_reminder_skips_inactive_revoked_and_non_manual_accounts(provider: Account) -> None:
    inactive = _account(ConnectorType.MANUAL, "Synthetic Old")
    Account.objects.filter(pk=inactive.pk).update(is_active=False)
    revoked = _account(ConnectorType.MANUAL, "Synthetic Gone")
    Connection.objects.filter(pk=revoked.connection_id).update(status="revoked")
    file_account = _account(ConnectorType.FILE, "Synthetic File")
    assert provider.connection.institution.connector_type != ConnectorType.MANUAL
    assert file_account.pk
    assert queue_valuation_reminders(today=NOV_1) == 0
    assert Notification.objects.count() == 0


@override_settings(VALUATION_REMINDER_DAY=5)
def test_reminder_waits_for_the_configured_day(manual: Account) -> None:
    assert queue_valuation_reminders(today=dt.date(2026, 11, 4)) == 0
    assert queue_valuation_reminders(today=dt.date(2026, 11, 5)) == 1


def test_reminder_account_ids_narrows_the_accounts(manual: Account) -> None:
    other = _account(ConnectorType.MANUAL, "Synthetic Two")
    assert queue_valuation_reminders(today=NOV_1, account_ids=[other.id]) == 1
    assert _keys() == [f"valuation_reminder:{other.id}:2026-11"]


def test_reminder_key_rolls_over_the_year(manual: Account) -> None:
    assert queue_valuation_reminders(today=dt.date(2026, 12, 1)) == 1
    assert queue_valuation_reminders(today=dt.date(2027, 1, 1)) == 1
    assert _keys() == [
        f"valuation_reminder:{manual.id}:2026-12",
        f"valuation_reminder:{manual.id}:2027-01",
    ]


@pytest.mark.parametrize("raw", ["0", "29", "x", "", "-1", "1.5"])
def test_reminder_day_setting_rejects_bad_values(raw: str) -> None:
    from spending.settings import parse_reminder_day

    with pytest.raises(ImproperlyConfigured):
        parse_reminder_day(raw)


@pytest.mark.parametrize(("raw", "day"), [("1", 1), ("28", 28), (" 15 ", 15)])
def test_reminder_day_setting_accepts_1_to_28(raw: str, day: int) -> None:
    from spending.settings import parse_reminder_day

    assert parse_reminder_day(raw) == day


def test_valuations_stage_only_touches_the_named_connections(manual: Account) -> None:
    other = _account(ConnectorType.MANUAL, "Synthetic Two")
    for a in (manual, other):
        ManualValuation.objects.create(account=a, as_of=DAY, amount=500, currency="GBP")
    result = ValuationsStage().run(StageContext(connection_ids=(manual.connection_id,)))
    assert (result.name, result.ok, dict(result.counts)) == (
        "valuations",
        True,
        {"snapshots": 1, "removed": 0},
    )
    assert list(BalanceSnapshot.objects.values_list("account_id", flat=True)) == [manual.id]
    result = ValuationsStage().run(StageContext())
    assert result.counts["snapshots"] == 2
    assert BalanceSnapshot.objects.count() == 2


def test_reminder_task_uses_the_local_date(
    manual: Account, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(timezone, "localdate", lambda: dt.date(2026, 12, 3))
    result = ValuationRemindersTask().run(StageContext())
    assert (result.name, result.ok, dict(result.counts)) == (
        "valuation_reminders",
        True,
        {"reminders_queued": 1},
    )
    assert _keys() == [f"valuation_reminder:{manual.id}:2026-12"]


def test_admin_bulk_delete_is_atomic_with_the_snapshot_refresh(
    manual: Account, monkeypatch: pytest.MonkeyPatch
) -> None:
    from django.contrib import admin as django_admin
    from django.test import RequestFactory

    from insights import admin as insights_admin

    ManualValuation.objects.create(account=manual, as_of=DAY, amount=100, currency="GBP")
    snapshot_valuations()
    valuations_before = list(ManualValuation.objects.values_list("pk", "as_of", "amount"))
    snapshots_before = _rows()
    assert snapshots_before

    def boom(_ids: object) -> None:
        raise RuntimeError("snapshot refresh failed")

    monkeypatch.setattr(insights_admin, "snapshot_valuations", boom)
    model_admin = insights_admin.ManualValuationAdmin(ManualValuation, django_admin.site)
    with pytest.raises(RuntimeError):
        model_admin.delete_queryset(RequestFactory().post("/"), ManualValuation.objects.all())
    assert list(ManualValuation.objects.values_list("pk", "as_of", "amount")) == valuations_before
    assert _rows() == snapshots_before


@override_settings(REPORTING_CURRENCY="GBP")
def test_card_valuation_entered_positive_is_stored_as_negative_snapshot(staff: Client) -> None:
    card = _account(ConnectorType.MANUAL, "Synthetic Card")
    card.type = Account.Type.CARD
    card.save()
    response = staff.post(ADD_URL, _post(card, amount=50000))
    assert response.status_code == 302
    assert ManualValuation.objects.get().amount == 50000
    assert _rows() == [(card.pk, DAY, -50000, "GBP", -50000, "GBP")]


def test_valuation_amount_help_text_says_cards_and_loans_are_stored_as_owed() -> None:
    help_text = str(ManualValuation._meta.get_field("amount").help_text)
    assert "negative" in help_text
    assert "card" in help_text.lower() and "loan" in help_text.lower()


def test_add_valuation_saves_and_snapshots() -> None:
    account = _account(ConnectorType.MANUAL, "Synthetic Pension", currency="GBP")
    valuation = add_valuation(account_id=account.id, as_of=DAY, amount=1234500)
    assert (valuation.pk, valuation.currency) == (ManualValuation.objects.get().pk, "GBP")
    assert BalanceSnapshot.objects.get(account=account).amount == 1234500


def test_add_valuation_rejects_unknown_and_non_manual_and_writes_nothing() -> None:
    bank = _account(ConnectorType.FILE, "Synthetic Bank")
    for account_id in (bank.id, 999999):
        with pytest.raises(ValidationError):
            add_valuation(account_id=account_id, as_of=DAY, amount=100)
    assert not ManualValuation.objects.exists()
    assert not BalanceSnapshot.objects.exists()
