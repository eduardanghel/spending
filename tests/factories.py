"""Factories for test data: one place that knows how to make a valid row of each model.

Each factory fills only what the database needs and gives unique fields a sequence, so a
test names just the fields it is about. Call `XFactory.create(...)` rather than
`XFactory(...)`: `create` is typed, the bare call returns `Any`.

Defaults follow the model's own defaults, with one exception: a connection is `active`,
because nearly every test needs a connection the pipeline will read. Values are synthetic.
"""

import datetime as dt
import uuid
from decimal import Decimal
from typing import Any

import factory
from django.contrib.auth.hashers import make_password
from django.contrib.auth.models import User
from django.utils import timezone
from factory.django import DjangoModelFactory

from connections.models import Account, BalanceSnapshot, Connection, Institution, RawRecord
from identity.models import RefreshToken
from insights.models import Budget, DebtTerms, ManualValuation, Subscription
from ledger.models import (
    Category,
    FxRate,
    RefundLink,
    Residence,
    Rule,
    Transaction,
    TransferPair,
    Trip,
)
from notify.models import Device, Notification
from ops.models import JobRun, SyncRequest

DAY = dt.date(2026, 11, 1)
NOW = dt.datetime(2026, 11, 1, 9, 0, tzinfo=dt.UTC)

# --- connections ---------------------------------------------------------------------


class InstitutionFactory(DjangoModelFactory[Institution]):
    class Meta:
        model = Institution

    name = factory.Sequence(lambda n: f"Synthetic Bank {n}")
    country = "GB"
    connector_type = "manual"


class ConnectionFactory(DjangoModelFactory[Connection]):
    class Meta:
        model = Connection

    institution = factory.SubFactory(InstitutionFactory)
    status = Connection.Status.ACTIVE


class AccountFactory(DjangoModelFactory[Account]):
    class Meta:
        model = Account

    connection = factory.SubFactory(ConnectionFactory)
    external_id = factory.Sequence(lambda n: f"factory-acc-{n}")
    name = factory.Sequence(lambda n: f"Synthetic account {n}")
    type = Account.Type.CURRENT
    currency = "GBP"


class BalanceSnapshotFactory(DjangoModelFactory[BalanceSnapshot]):
    class Meta:
        model = BalanceSnapshot

    account = factory.SubFactory(AccountFactory)
    as_of = DAY
    amount = 0
    currency = factory.SelfAttribute("account.currency")


class RawRecordFactory(DjangoModelFactory[RawRecord]):
    class Meta:
        model = RawRecord

    connection = factory.SubFactory(ConnectionFactory)
    kind = RawRecord.Kind.TRANSACTIONS
    payload: Any = factory.LazyFunction(lambda: {"pages": []})
    fetched_at = NOW
    hash = factory.Sequence(lambda n: f"raw-{n}")


# --- ledger --------------------------------------------------------------------------


class CategoryFactory(DjangoModelFactory[Category]):
    class Meta:
        model = Category

    name = factory.Sequence(lambda n: f"Category {n}")


class TripFactory(DjangoModelFactory[Trip]):
    class Meta:
        model = Trip

    name = factory.Sequence(lambda n: f"Trip {n}")
    start = DAY


class ResidenceFactory(DjangoModelFactory[Residence]):
    class Meta:
        model = Residence

    country = "GB"
    since = factory.Sequence(lambda n: dt.date(2000, 1, 1) + dt.timedelta(days=n))


class FxRateFactory(DjangoModelFactory[FxRate]):
    class Meta:
        model = FxRate

    date = factory.Sequence(lambda n: DAY - dt.timedelta(days=n))
    currency = "EUR"
    quote_currency = "GBP"
    rate = Decimal("0.85")


class TransactionFactory(DjangoModelFactory[Transaction]):
    """A booked spend of 12.34 in the account's currency."""

    class Meta:
        model = Transaction

    account = factory.SubFactory(AccountFactory)
    dedupe_hash = factory.Sequence(lambda n: f"hash-{n}")
    booked_on = DAY
    amount = -1234
    currency = factory.SelfAttribute("account.currency")

    class Params:
        # A GBP row after the FX stage: same currency, so the amount carries over as is.
        # Only meaningful for GBP rows; other currencies need a real rate.
        converted = factory.Trait(
            reporting_currency="GBP",
            amount_reporting=factory.SelfAttribute("amount"),
            fx_source=Transaction.FxSource.NONE,
        )


class TransferPairFactory(DjangoModelFactory[TransferPair]):
    """Ten pounds out of one account and into another."""

    class Meta:
        model = TransferPair

    out_txn = factory.SubFactory(TransactionFactory, amount=-1000)
    in_txn = factory.SubFactory(TransactionFactory, amount=1000)
    confidence = Decimal("1")
    method = TransferPair.Method.MANUAL


class RefundLinkFactory(DjangoModelFactory[RefundLink]):
    """A partial refund back to the account the purchase came from."""

    class Meta:
        model = RefundLink

    original_txn = factory.SubFactory(TransactionFactory, amount=-1000)
    refund_txn = factory.SubFactory(
        TransactionFactory, account=factory.SelfAttribute("..original_txn.account"), amount=500
    )


class RuleFactory(DjangoModelFactory[Rule]):
    """No defaults beyond the model's: every `match_*` and `set_*` changes what a rule does."""

    class Meta:
        model = Rule


# --- insights ------------------------------------------------------------------------


class BudgetFactory(DjangoModelFactory[Budget]):
    class Meta:
        model = Budget

    category = factory.SubFactory(CategoryFactory)
    month = DAY
    limit = 10_000
    currency = "GBP"


class SubscriptionFactory(DjangoModelFactory[Subscription]):
    class Meta:
        model = Subscription

    merchant = factory.Sequence(lambda n: f"Synthetic Service {n}")
    interval_days = 30
    typical_amount = 999
    currency = "GBP"
    last_seen = DAY


class ManualValuationFactory(DjangoModelFactory[ManualValuation]):
    class Meta:
        model = ManualValuation

    account = factory.SubFactory(AccountFactory, type=Account.Type.PENSION)
    as_of = DAY
    amount = 0
    currency = factory.SelfAttribute("account.currency")


class DebtTermsFactory(DjangoModelFactory[DebtTerms]):
    class Meta:
        model = DebtTerms

    account = factory.SubFactory(AccountFactory, type=Account.Type.CARD)
    currency = factory.SelfAttribute("account.currency")


# --- notify, ops, identity -----------------------------------------------------------


class DeviceFactory(DjangoModelFactory[Device]):
    class Meta:
        model = Device

    apns_token = factory.Sequence(lambda n: f"apns-token-{n}")


class NotificationFactory(DjangoModelFactory[Notification]):
    class Meta:
        model = Notification

    type = Notification.Type.SYNC_ISSUE
    dedupe_key = factory.Sequence(lambda n: f"dedupe-{n}")


class JobRunFactory(DjangoModelFactory[JobRun]):
    class Meta:
        model = JobRun

    name = JobRun.Name.SYNC
    trigger = JobRun.Trigger.MANUAL


class SyncRequestFactory(DjangoModelFactory[SyncRequest]):
    class Meta:
        model = SyncRequest


class UserFactory(DjangoModelFactory[User]):
    class Meta:
        model = User

    username = factory.Sequence(lambda n: f"user-{n}")
    # Unusable, like `create_user` without one: hashing a real password costs every test.
    password = factory.LazyFunction(lambda: make_password(None))


class RefreshTokenFactory(DjangoModelFactory[RefreshToken]):
    class Meta:
        model = RefreshToken

    user = factory.SubFactory(UserFactory)
    family = factory.LazyFunction(uuid.uuid4)
    token_hash = factory.Sequence(lambda n: f"{n:064x}")
    # Relative to the real clock: a fixed date would expire under the token checks one day.
    expires_at = factory.LazyFunction(lambda: timezone.now() + dt.timedelta(days=30))
