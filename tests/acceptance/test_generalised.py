"""Nothing about the world or Eddie is hardcoded (#101), checked on the deployed stack."""

import datetime as dt
import uuid
from decimal import Decimal

import pytest
from django.db import IntegrityError, transaction
from django.db.backends.base.base import BaseDatabaseWrapper

from tests.acceptance.conftest import require_env


def test_reporting_currency_and_time_zone_come_from_the_environment(
    db_connection: BaseDatabaseWrapper,
) -> None:
    from django.conf import settings

    assert require_env("REPORTING_CURRENCY") == settings.REPORTING_CURRENCY
    assert require_env("TIME_ZONE") == settings.TIME_ZONE


def test_any_iso_currency_converts_into_any_reporting_currency(
    db_connection: BaseDatabaseWrapper,
) -> None:
    """A currency no code mentions, converted into a reporting currency other than GBP."""
    from connections.models import Account, Connection, Institution
    from ledger.models import Transaction
    from spending.money import Money, convert

    name = f"Acceptance Generalised {uuid.uuid4().hex[:12]}"
    institution = Institution.objects.create(name=name, country="", connector_type="manual")
    try:
        connection = Connection.objects.create(institution=institution, status="active")
        account = Account.objects.create(
            connection=connection,
            external_id="acceptance-clf",
            name="Synthetic",
            type="current",
            currency="CLF",  # four decimal places in ISO 4217
        )
        rate = Decimal("41.2345678901")
        converted = convert(Money(-12345, "CLF"), rate, "JPY")

        def txn(n: int, **fields: object) -> Transaction:
            return Transaction.objects.create(
                account=account,
                dedupe_hash=f"acceptance-generalised-{n}",
                booked_on=dt.date(2010, 3, 1),
                **fields,
            )

        txn(
            1,
            amount=-12345,
            currency="CLF",
            amount_reporting=converted.minor,
            reporting_currency="JPY",
            fx_rate=rate,
            fx_source="ecb",
        )
        txn(2, amount=-500, currency="EUR", amount_reporting=-500, reporting_currency="EUR")
        with pytest.raises(IntegrityError), transaction.atomic():
            # Already in the reporting currency, so the amounts must agree, whatever it is.
            txn(3, amount=-500, currency="EUR", amount_reporting=-499, reporting_currency="EUR")

        stored = Transaction.objects.get(account=account, dedupe_hash="acceptance-generalised-1")
        assert (stored.amount_reporting, stored.reporting_currency) == (converted.minor, "JPY")
        assert converted.minor == -51  # -1.2345 CLF x 41.23... = -50.904 yen, rounded once
    finally:
        Transaction.objects.filter(account__connection__institution=institution).delete()
        Account.objects.filter(connection__institution=institution).delete()
        Connection.objects.filter(institution=institution).delete()
        institution.delete()
