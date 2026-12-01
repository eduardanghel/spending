"""Push delivery on staging, checked without ever reaching a real phone.

Synthetic rows and devices are always delivered in a run scoped to their own ids. Eddie's
TestFlight app registers a real device on staging, so an unscoped run would push to it.
Messages carry ids, statuses and counts only, never tokens or payload figures."""

import secrets
import uuid
import warnings
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

import pytest
from django.db.backends.base.base import BaseDatabaseWrapper

KEY_REASON = "APNs key not set (M5-H1)"


def _snapshot(
    exclude_notifications: list[int], exclude_devices: list[int]
) -> dict[str, dict[int, tuple[Any, ...]]]:
    """What a scoped run must leave alone: every other live row and every other device."""
    from notify.models import Device, Notification

    rows = Notification.objects.filter(
        status__in=[Notification.Status.PENDING, Notification.Status.SENDING]
    ).exclude(pk__in=exclude_notifications)
    return {
        "rows": {r[0]: r[1:] for r in rows.values_list("pk", "status", "attempts", "claimed_at")},
        "devices": {
            d[0]: d[1:]
            for d in Device.objects.exclude(pk__in=exclude_devices).values_list("pk", "is_active")
        },
    }


def _untouched(
    before: dict[str, dict[int, tuple[Any, ...]]], ids: list[int], devs: list[int]
) -> bool:
    """True when every row and device seen before is unchanged. New ids are ignored."""
    after = _snapshot(ids, devs)
    return all(
        after[kind].get(pk) == value for kind in before for pk, value in before[kind].items()
    )


def _say(record_property: Callable[[str, object], None], path: str) -> None:
    """State which client ran. The acceptance job runs pytest with -rA, which reprints a
    passed test's captured stdout, so the verifier reads this line in the job's log."""
    record_property("push_path", path)
    print(f"push delivery ran against the {path}")


@contextmanager
def _delivery_client(record_property: Callable[[str, object], None]) -> Iterator[Any]:
    """Yield the client for `deliver`: None for the real APNs path, else a fake.

    The fake path turns APNs on with test settings, because `deliver` does nothing
    while the key id, team id or topic is unset."""
    from django.test import override_settings

    from notify.apns import apns_enabled

    if apns_enabled():
        _say(record_property, "real APNs client")
        yield None
        return
    from tests.acceptance.fake_apns import FakeApnsClient

    _say(record_property, "fake APNs client (APNs not configured here, M5-H1)")
    warnings.warn("push delivery ran against the fake APNs client (M5-H1)", stacklevel=2)
    with override_settings(APNS_KEY_ID="TESTKEY", APNS_TEAM_ID="TESTTEAM", APNS_TOPIC="test.topic"):
        yield FakeApnsClient(default=(400, "BadDeviceToken"))


def test_apns_key_is_accepted(db_connection: BaseDatabaseWrapper) -> None:
    from datetime import UTC, datetime

    import httpx
    from django.conf import settings

    from connections.secrets import get_secret_store
    from notify.apns import ApnsClient, apns_enabled, build_http
    from notify.domain.apns import Push

    if not apns_enabled():
        pytest.skip(KEY_REASON)
    key = get_secret_store().read(settings.APNS_KEY_SECRET_REF)
    http: httpx.Client = build_http()
    try:
        client = ApnsClient(
            key, settings.APNS_KEY_ID, settings.APNS_TEAM_ID, settings.APNS_TOPIC, http
        )
        push = Push("background", "", "", "", uuid.uuid4().hex[:32])
        result = client.send("0" * 64, "production", push, datetime.now(UTC))
    finally:
        http.close()
    assert (result.status, result.reason) == (400, "BadDeviceToken"), (
        f"APNs answered {result.status} {result.reason}; 403 means the key, team or topic is wrong"
    )


def test_delivery_on_staging_drops_a_fake_device(
    db_connection: BaseDatabaseWrapper, record_property: Callable[[str, object], None]
) -> None:
    from django.utils import timezone

    from insights.services.push import deliver
    from notify.models import Device, Notification
    from notify.services import register_device

    token = secrets.token_hex(32)
    dedupe_key = f"acceptance-push-{uuid.uuid4().hex}"
    try:
        device, _ = register_device(token)
        row = Notification.objects.create(
            type=Notification.Type.PENSION_REMINDER,
            payload={"month": "2026-01"},
            dedupe_key=dedupe_key,
        )
        before = _snapshot([row.pk], [device.pk])
        with _delivery_client(record_property) as client:
            counts = deliver(
                timezone.now(), client=client, notification_ids=[row.pk], device_ids=[device.pk]
            )
        device.refresh_from_db()
        row.refresh_from_db()
        assert not device.is_active, f"the fake device stayed active; counts={counts}"
        assert row.status != Notification.Status.SENT, f"synthetic row was sent; counts={counts}"
        assert counts.get("devices_dropped") == 1, f"counts={counts}"
        assert _untouched(before, [row.pk], [device.pk]), "a scoped run touched other rows"
    finally:
        Notification.objects.filter(dedupe_key=dedupe_key).delete()
        Device.objects.filter(apns_token=token).delete()


def test_superseded_80_on_staging(
    db_connection: BaseDatabaseWrapper, record_property: Callable[[str, object], None]
) -> None:
    from django.utils import timezone

    from insights.services.push import deliver
    from notify.models import Device, Notification
    from notify.services import register_device

    run = uuid.uuid4().hex
    token = secrets.token_hex(32)
    # No such category, so the 100% row can't render and fails without any push being sent.
    payload = {"category_id": 2_000_000_000, "month": "2026-01"}
    rows: dict[int, Any] = {}
    ids: list[int] = []
    try:
        device, _ = register_device(token)
        for threshold in (80, 100):
            rows[threshold] = Notification.objects.create(
                type=Notification.Type.BUDGET_THRESHOLD,
                payload={**payload, "threshold": threshold},
                dedupe_key=f"acceptance-push-{run}-{threshold}",
            )
            ids.append(rows[threshold].pk)
        before = _snapshot(ids, [device.pk])
        with _delivery_client(record_property) as client:
            counts = deliver(
                timezone.now(), client=client, notification_ids=ids, device_ids=[device.pk]
            )
        for r in rows.values():
            r.refresh_from_db()
        eighty, hundred = rows[80], rows[100]
        assert (eighty.status, eighty.last_error) == (Notification.Status.SKIPPED, "superseded"), (
            f"80% row is {eighty.status}/{eighty.last_error}; counts={counts}"
        )
        assert hundred.status != Notification.Status.SENT, f"100% row was sent; counts={counts}"
        assert counts.get("superseded") == 1, f"counts={counts}"
        assert _untouched(before, ids, [device.pk]), "a scoped run touched other rows"
    finally:
        Notification.objects.filter(dedupe_key__startswith=f"acceptance-push-{run}-").delete()
        Device.objects.filter(apns_token=token).delete()


def test_stale_row_a_phone_has_is_sent_on_staging(
    db_connection: BaseDatabaseWrapper, record_property: Callable[[str, object], None]
) -> None:
    import datetime as dt

    from django.utils import timezone

    from insights.services.push import deliver
    from notify.models import Device, Notification
    from notify.services import STALE_AFTER, register_device

    run = uuid.uuid4().hex
    token, other_token = secrets.token_hex(32), secrets.token_hex(32)
    try:
        device, _ = register_device(token)
        # A device the row never reached: giving it the row now would drop it.
        other, _ = register_device(other_token)
        devs = [device.pk, other.pk]
        row = Notification.objects.create(
            type=Notification.Type.PENSION_REMINDER,
            payload={"account_id": 2_000_000_000, "month": "2026-01"},
            dedupe_key=f"acceptance-push-{run}-stale",
            sent_to=[device.pk],
        )
        now = timezone.now()
        Notification.objects.filter(pk=row.pk).update(
            created_at=now - STALE_AFTER - dt.timedelta(minutes=1)
        )
        before = _snapshot([row.pk], devs)
        with _delivery_client(record_property) as client:
            counts = deliver(now, client=client, notification_ids=[row.pk], device_ids=devs)
        row.refresh_from_db()
        other.refresh_from_db()
        assert (row.status, row.last_error) == (Notification.Status.SENT, "stale"), (
            f"row is {row.status}/{row.last_error}; counts={counts}"
        )
        assert row.sent_to == [device.pk]
        # APNs refuses the fake token, so any push to it would have dropped the device.
        assert other.is_active, f"the stale row went out again; counts={counts}"
        assert counts.get("devices_dropped") == 0, f"counts={counts}"
        assert _untouched(before, [row.pk], devs), "a scoped run touched other rows"
    finally:
        Notification.objects.filter(dedupe_key__startswith=f"acceptance-push-{run}-").delete()
        Device.objects.filter(apns_token__in=[token, other_token]).delete()


def test_superseded_80_a_phone_has_is_sent_on_staging(
    db_connection: BaseDatabaseWrapper, record_property: Callable[[str, object], None]
) -> None:
    from django.utils import timezone

    from insights.services.push import deliver
    from notify.models import Device, Notification
    from notify.services import register_device

    run = uuid.uuid4().hex
    token, other_token = secrets.token_hex(32), secrets.token_hex(32)
    # No such category, so the 100% row can't render and fails without any push being sent.
    payload = {"category_id": 2_000_000_000, "month": "2026-01"}
    rows: dict[int, Any] = {}
    try:
        device, _ = register_device(token)
        # A device the 80% row never reached: giving it the row now would drop it.
        other, _ = register_device(other_token)
        devs = [device.pk, other.pk]
        for threshold in (80, 100):
            rows[threshold] = Notification.objects.create(
                type=Notification.Type.BUDGET_THRESHOLD,
                payload={**payload, "threshold": threshold},
                dedupe_key=f"acceptance-push-{run}-{threshold}",
                sent_to=[device.pk] if threshold == 80 else [],
            )
        ids = [r.pk for r in rows.values()]
        before = _snapshot(ids, devs)
        with _delivery_client(record_property) as client:
            counts = deliver(timezone.now(), client=client, notification_ids=ids, device_ids=devs)
        for r in rows.values():
            r.refresh_from_db()
        other.refresh_from_db()
        eighty = rows[80]
        assert (eighty.status, eighty.last_error) == (Notification.Status.SENT, "superseded"), (
            f"80% row is {eighty.status}/{eighty.last_error}; counts={counts}"
        )
        assert eighty.sent_to == [device.pk]
        assert counts.get("superseded") == 1, f"counts={counts}"
        assert other.is_active, f"the 80% row went out again; counts={counts}"
        assert counts.get("devices_dropped") == 0, f"counts={counts}"
        assert _untouched(before, ids, devs), "a scoped run touched other rows"
    finally:
        Notification.objects.filter(dedupe_key__startswith=f"acceptance-push-{run}-").delete()
        Device.objects.filter(apns_token__in=[token, other_token]).delete()


def test_pre_existing_rows_skipped(db_connection: BaseDatabaseWrapper) -> None:
    from notify.models import Notification

    with db_connection.cursor() as cursor:
        cursor.execute(
            "SELECT applied FROM django_migrations WHERE app = %s AND name = %s",
            ["notify", "0003_delivery_state"],
        )
        found = cursor.fetchone()
    assert found, "notify 0003_delivery_state is not in django_migrations"
    applied = found[0]
    old_pending = Notification.objects.filter(
        created_at__lt=applied, status=Notification.Status.PENDING
    )
    assert not old_pending.exists(), (
        f"{old_pending.count()} rows older than the delivery-state migration are still pending: "
        f"ids {list(old_pending.values_list('pk', flat=True)[:20])}"
    )


@pytest.mark.parametrize("change", ["deactivated", "retyped"])
def test_promo_for_a_closed_account_is_skipped_on_staging(
    db_connection: BaseDatabaseWrapper, record_property: Callable[[str, object], None], change: str
) -> None:
    import datetime as dt

    from django.utils import timezone

    from connections.models import Account
    from insights.services.push import deliver
    from notify.models import Device, Notification
    from notify.services import register_device
    from tests.acceptance.insights_data import add_debt_terms, synthetic_account

    today = timezone.localdate()
    ends = today + dt.timedelta(days=30)
    token = secrets.token_hex(32)
    dedupe_key = f"acceptance-push-{uuid.uuid4().hex}"
    with synthetic_account("Promo push", kind="card", connector_type="file") as card:
        try:
            add_debt_terms(card, apr="24.900", promo_apr="0", promo_ends_on=ends)
            device, _ = register_device(token)
            row = Notification.objects.create(
                type=Notification.Type.PROMO_ENDING,
                payload={
                    "account_id": card.pk,
                    "promo_ends_on": ends.isoformat(),
                    "days_left": 30,
                },
                dedupe_key=dedupe_key,
            )
            if change == "deactivated":
                Account.objects.filter(pk=card.pk).update(is_active=False)
            else:
                Account.objects.filter(pk=card.pk).update(type=Account.Type.CURRENT)
            before = _snapshot([row.pk], [device.pk])
            with _delivery_client(record_property) as client:
                counts = deliver(
                    timezone.now(),
                    client=client,
                    notification_ids=[row.pk],
                    device_ids=[device.pk],
                )
            row.refresh_from_db()
            device.refresh_from_db()
            assert (row.status, row.last_error) == (
                Notification.Status.SKIPPED,
                "account_gone",
            ), f"the row for a {change} account is {row.status}/{row.last_error}; counts={counts}"
            assert counts.get("skipped") == 1, f"counts={counts}"
            # Nothing was sent, so the fake device was never refused and stays active.
            assert device.is_active, f"the row reached the device; counts={counts}"
            assert _untouched(before, [row.pk], [device.pk]), "a scoped run touched other rows"
        finally:
            Notification.objects.filter(dedupe_key=dedupe_key).delete()
            Device.objects.filter(apns_token=token).delete()


def test_promo_date_moved_and_moved_back_warns_once_on_staging(
    db_connection: BaseDatabaseWrapper, record_property: Callable[[str, object], None]
) -> None:
    import datetime as dt

    from django.utils import timezone

    from insights.models import DebtTerms
    from insights.services.alerts import queue_promo_warnings
    from insights.services.push import deliver
    from notify.models import Device, Notification
    from notify.services import register_device
    from tests.acceptance.insights_data import add_debt_terms, synthetic_account

    today = timezone.localdate()
    first, second = today + dt.timedelta(days=30), today + dt.timedelta(days=40)
    token = secrets.token_hex(32)
    with synthetic_account("Promo moved", kind="card", connector_type="file") as card:
        keys = [f"promo:{card.pk}:{day.isoformat()}" for day in (first, second)]
        try:
            add_debt_terms(card, apr="24.900", promo_apr="0", promo_ends_on=first)
            device, _ = register_device(token)

            def queue() -> int:
                return queue_promo_warnings(today, account_ids=[card.pk])

            def move_to(day: dt.date) -> None:
                DebtTerms.objects.filter(account=card).update(promo_ends_on=day)

            def send() -> dict[str, int]:
                ids = list(
                    Notification.objects.filter(dedupe_key__in=keys).values_list("pk", flat=True)
                )
                with _delivery_client(record_property) as client:
                    return deliver(
                        timezone.now(), client=client, notification_ids=ids, device_ids=[device.pk]
                    )

            def state(day: dt.date) -> tuple[str, str]:
                row = Notification.objects.get(dedupe_key=f"promo:{card.pk}:{day.isoformat()}")
                return row.status, row.last_error

            assert queue() == 1, "no warning queued for the first date"
            move_to(second)
            first_run = send()
            assert state(first) == ("skipped", "promo_changed"), f"{state(first)}; {first_run}"
            assert queue() == 1, "no warning queued for the second date"
            move_to(first)
            second_run = send()
            assert state(second) == ("skipped", "promo_changed"), f"{state(second)}; {second_run}"
            assert (
                first_run.get("devices_dropped", 0) + second_run.get("devices_dropped", 0) == 0
            ), f"a stale warning reached the device: {first_run} {second_run}"

            assert queue() == 1, "the first date's warning was not queued again"
            assert state(first) == ("pending", ""), f"first date's row is {state(first)}"
            assert queue() == 0, "the first date's warning was queued twice"
            before = _snapshot(
                list(Notification.objects.filter(dedupe_key__in=keys).values_list("pk", flat=True)),
                [device.pk],
            )
            last_run = send()
            # The fake device is refused, so the row that reached it ends skipped/no_device
            # and the device is dropped. Only the first date's row may get that far.
            assert last_run.get("devices_dropped") == 1, f"the warning never went out: {last_run}"
            assert state(first) == ("skipped", "no_device"), f"first date's row is {state(first)}"
            assert state(second) == ("skipped", "promo_changed"), f"{state(second)}"
            assert (
                Notification.objects.filter(dedupe_key__startswith=f"promo:{card.pk}:").count() == 2
            )
            assert _untouched(
                before,
                list(Notification.objects.filter(dedupe_key__in=keys).values_list("pk", flat=True)),
                [device.pk],
            ), "a scoped run touched other rows"
        finally:
            Notification.objects.filter(dedupe_key__startswith=f"promo:{card.pk}:").delete()
            Device.objects.filter(apns_token=token).delete()
