"""Manual valuations reach net worth as balance snapshots, checked on the deployed stack.

Messages carry dates, currency codes, ids and counts only, never amounts."""

import datetime as dt
import uuid

from django.db.backends.base.base import BaseDatabaseWrapper

FX_LAG_DAYS = 7  # old enough that the ECB has published for it, whatever day this runs


def test_manual_valuation_on_staging(db_connection: BaseDatabaseWrapper) -> None:
    from django.conf import settings
    from django.contrib import admin
    from django.test import RequestFactory
    from django.utils import timezone

    from connections.admin import AccountAdmin, InstitutionAdmin
    from connections.models import Account, BalanceSnapshot, Connection, Institution
    from insights.models import ManualValuation
    from insights.services.valuations import queue_valuation_reminders
    from insights.stages import ValuationsStage
    from ledger.models import FxRate
    from ledger.pipeline import StageContext
    from ledger.services.fx import MAX_AGE_DAYS
    from ledger.stages import FxStage
    from notify.models import Notification
    from spending.money import Money, convert

    reporting = settings.REPORTING_CURRENCY
    foreign = "EUR" if reporting != "EUR" else "USD"
    request = RequestFactory().get("/")
    institution_admin = InstitutionAdmin(Institution, admin.site)
    account_admin = AccountAdmin(Account, admin.site)

    name = f"Acceptance Valuation {uuid.uuid4().hex[:12]}"
    institution = Institution.objects.create(name=name, country="", connector_type="manual")
    account_ids: list[int] = []
    try:
        assert "connector_type" not in institution_admin.get_readonly_fields(request, institution)
        connection = Connection.objects.create(
            institution=institution, status=Connection.Status.ACTIVE
        )
        assert "connector_type" in institution_admin.get_readonly_fields(request, institution)

        def account(external_id: str, currency: str, *, is_active: bool = True) -> Account:
            created = Account.objects.create(
                connection=connection,
                external_id=external_id,
                name="Synthetic pension",
                type="pension",
                currency=currency,
                is_active=is_active,
            )
            account_ids.append(created.id)
            return created

        home = account("acceptance-valuation", reporting)
        # Inactive, so the real daily job never queues a reminder for its older valuation.
        abroad = account("acceptance-valuation-fx", foreign, is_active=False)
        assert "currency" not in account_admin.get_readonly_fields(request, home)

        # Dated today, so the real daily job, running at any point in this test, finds
        # the month valued and queues no reminder for this account.
        today = timezone.localdate()
        fx_day = today - dt.timedelta(days=FX_LAG_DAYS)
        for target, as_of, amount, currency in (
            (home, today, 1234567, reporting),
            (abroad, fx_day, 7654321, foreign),
        ):
            valuation = ManualValuation(
                account=target, as_of=as_of, amount=amount, currency=currency
            )
            valuation.full_clean()
            valuation.save()
        assert "currency" in account_admin.get_readonly_fields(request, home)

        ctx = StageContext(connection_ids=(connection.id,))
        for stage in (ValuationsStage(), FxStage()):
            result = stage.run(ctx)
            assert result.ok, f"the {result.name} stage failed"

        snapshots = list(BalanceSnapshot.objects.filter(account=home))
        assert len(snapshots) == 1, f"expected one snapshot, found {len(snapshots)}"
        snapshot = snapshots[0]
        assert snapshot.as_of == today
        assert snapshot.amount == 1234567
        assert snapshot.currency == reporting
        assert snapshot.reporting_currency == reporting
        assert snapshot.amount_reporting == snapshot.amount

        snapshots = list(BalanceSnapshot.objects.filter(account=abroad))
        assert len(snapshots) == 1, f"expected one {foreign} snapshot, found {len(snapshots)}"
        snapshot = snapshots[0]
        assert (snapshot.as_of, snapshot.currency) == (fx_day, foreign)
        assert snapshot.amount == 7654321
        assert snapshot.amount_reporting is not None, (
            f"the {foreign} snapshot for {fx_day} was not converted to {reporting}"
        )
        assert snapshot.reporting_currency == reporting
        rates = dict(
            FxRate.objects.filter(
                quote_currency=reporting,
                currency=foreign,
                date__range=(fx_day - dt.timedelta(days=MAX_AGE_DAYS), fx_day),
            ).values_list("date", "rate")
        )
        assert rates, f"no cached ECB {foreign}/{reporting} rate for {fx_day}"
        rate = rates[max(rates)]
        expected = convert(Money(7654321, foreign), rate, reporting).minor
        assert snapshot.amount_reporting == expected, (
            f"the {foreign} snapshot was not converted at the ECB rate for {fx_day}"
        )

        # Only the next month's key is this test's own: nothing else can queue it.
        next_month = (today.replace(day=1) + dt.timedelta(days=32)).replace(
            day=settings.VALUATION_REMINDER_DAY
        )
        key = f"valuation_reminder:{home.id}:{next_month:%Y-%m}"
        first = queue_valuation_reminders(today=next_month, account_ids=[home.id])
        second = queue_valuation_reminders(today=next_month, account_ids=[home.id])
        assert (first, second) == (1, 0), f"reminders queued {first} then {second}"
        reminders = list(Notification.objects.filter(dedupe_key=key))
        assert len(reminders) == 1, f"expected one reminder for {key}, found {len(reminders)}"
        assert reminders[0].type == Notification.Type.PENSION_REMINDER
    finally:
        for account_id in account_ids:
            Notification.objects.filter(
                dedupe_key__startswith=f"valuation_reminder:{account_id}:"
            ).delete()
        BalanceSnapshot.objects.filter(account__connection__institution=institution).delete()
        ManualValuation.objects.filter(account__connection__institution=institution).delete()
        Account.objects.filter(connection__institution=institution).delete()
        Connection.objects.filter(institution=institution).delete()
        institution.delete()
