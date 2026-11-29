"""The debt view reads card balances and promo terms, checked on the deployed stack."""

import datetime as dt
import uuid
from decimal import Decimal

from django.db.backends.base.base import BaseDatabaseWrapper


def test_debt_view_on_staging(db_connection: BaseDatabaseWrapper) -> None:
    from django.conf import settings
    from django.utils import timezone

    from connections.models import Account, BalanceSnapshot, Connection, Institution
    from insights.domain.debt import month_ends
    from insights.models import DebtTerms
    from insights.selectors import debts
    from insights.stages import PromoWarningsTask
    from ledger.pipeline import StageContext
    from ledger.services.snapshots import write_snapshot
    from notify.models import Notification

    currency = settings.REPORTING_CURRENCY
    tag = uuid.uuid4().hex[:12]
    today = timezone.localdate()
    promo_ends_on = today + dt.timedelta(days=30)
    institution = Institution.objects.create(
        name=f"Acceptance Debts {tag}", country="", connector_type="file"
    )
    dedupe_key = ""
    try:
        connection = Connection.objects.create(
            institution=institution, status=Connection.Status.ACTIVE
        )
        card = Account.objects.create(
            connection=connection,
            external_id=f"acceptance-debts-{tag}",
            name=f"Acceptance Debts {tag}",
            type="card",
            currency=currency,
        )
        dedupe_key = f"promo:{card.id}:{promo_ends_on.isoformat()}"
        ends = month_ends(today)
        # ends[0] predates the first snapshot, so it is skipped: 600000 fell over 2 months.
        write_snapshot(card, ends[1], -300000, currency)
        write_snapshot(card, ends[2], -270000, currency)
        write_snapshot(card, ends[3], -240000, currency)
        write_snapshot(card, today, -210000, currency)
        terms = DebtTerms(
            account=card,
            apr=Decimal("24.900"),
            promo_apr=Decimal("0"),
            promo_ends_on=promo_ends_on,
            currency=currency,
        )
        terms.full_clean()
        terms.save()

        lines = debts(today, account_ids=[card.id])
        assert len(lines) == 1, f"expected one debt line, got {len(lines)}"
        line = lines[0]
        assert line.owed == 210000, f"owed was {line.owed}"
        assert line.monthly_payment == 30000, f"monthly payment was {line.monthly_payment}"
        assert line.projection is not None, "no payoff projection"
        assert line.projection.payoff_on is not None, "the projection never pays off"
        assert line.promo_warning is True, "no promo warning 30 days before the promo ends"

        for attempt in (1, 2):
            result = PromoWarningsTask().run(StageContext(connection_ids=(connection.id,)))
            assert result.ok, f"the {result.name} task failed on run {attempt}"
        sent = Notification.objects.filter(dedupe_key=dedupe_key)
        assert sent.count() == 1, f"expected one promo notification, got {sent.count()}"
        assert sent.get().type == Notification.Type.PROMO_ENDING, "wrong notification type"
    finally:
        if dedupe_key:
            Notification.objects.filter(dedupe_key=dedupe_key).delete()
        DebtTerms.objects.filter(account__connection__institution=institution).delete()
        BalanceSnapshot.objects.filter(account__connection__institution=institution).delete()
        Account.objects.filter(connection__institution=institution).delete()
        Connection.objects.filter(institution=institution).delete()
        institution.delete()
