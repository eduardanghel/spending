"""Synthetic data for the insight acceptance tests, each piece removed when its block ends.

Names carry a random tag, so staging's real rows and other runs never collide with them.
Django models are imported inside the functions, because this module is imported before
the database is configured.
"""

import datetime as dt
import uuid
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from spending.money import minor_exponent

if TYPE_CHECKING:
    from connections.models import Account
    from ledger.models import Category, Transaction, Trip
    from ledger.pipeline import Stage


def new_tag() -> str:
    return uuid.uuid4().hex[:12]


@contextmanager
def synthetic_account(
    label: str,
    *,
    kind: str = "current",
    connector_type: str = "manual",
    currency: str | None = None,
) -> Iterator["Account"]:
    """An institution, connection and account of one `kind`, deleted with everything on it.
    The account is in the reporting currency unless `currency` says otherwise."""
    from django.conf import settings

    from connections.models import Account, BalanceSnapshot, Connection, Institution
    from insights.models import DebtTerms, Subscription
    from ledger.models import Transaction

    name = f"Acceptance {label} {new_tag()}"
    institution = Institution.objects.create(name=name, country="", connector_type=connector_type)
    try:
        connection = Connection.objects.create(
            institution=institution, status=Connection.Status.ACTIVE
        )
        yield Account.objects.create(
            connection=connection,
            external_id=f"acceptance-{uuid.uuid4().hex}",
            name=name,
            type=kind,
            currency=currency or settings.REPORTING_CURRENCY,
        )
    finally:
        accounts = Account.objects.filter(connection__institution=institution)
        Transaction.objects.filter(account__in=accounts).delete()
        BalanceSnapshot.objects.filter(account__in=accounts).delete()
        Subscription.objects.filter(account__in=accounts).delete()
        DebtTerms.objects.filter(account__in=accounts).delete()
        accounts.delete()
        Connection.objects.filter(institution=institution).delete()
        institution.delete()


def add_transaction(
    account: "Account",
    *,
    amount: int,
    day: dt.date,
    merchant: str,
    category: "Category | None" = None,
    **extra: Any,
) -> "Transaction":
    """A booked spend (or income) row already in the reporting currency."""
    from django.conf import settings

    from ledger.models import FlowKind, Transaction

    fields: dict[str, Any] = {
        "account": account,
        "dedupe_hash": uuid.uuid4().hex,
        "booked_on": day,
        "amount": amount,
        "currency": account.currency,
        "amount_reporting": amount,
        "reporting_currency": settings.REPORTING_CURRENCY,
        "merchant": merchant,
        "status": Transaction.Status.BOOKED,
        "flow_kind": FlowKind.SPEND if amount < 0 else FlowKind.INCOME,
        "category": category,
    }
    return Transaction.objects.create(**{**fields, **extra})


def add_raw_transaction(
    account: "Account", *, amount: int, day: dt.date, merchant: str, **extra: Any
) -> "Transaction":
    """A row as ingest leaves it, in the account's currency, for tests that run the stages
    over it: no flow kind and no reporting amount unless `extra` sets them."""
    from ledger.models import Transaction

    fields: dict[str, Any] = {
        "account": account,
        "dedupe_hash": uuid.uuid4().hex,
        "booked_on": day,
        "amount": amount,
        "currency": account.currency,
        "merchant": merchant,
    }
    return Transaction.objects.create(**{**fields, **extra})


def run_stages(connection_id: int, *stages: "Stage") -> dict[str, Mapping[str, int]]:
    """Run `stages` in order on one connection, failing if any fails. Gives each stage's
    counts by its name."""
    from ledger.pipeline import StageContext

    ctx = StageContext(connection_ids=(connection_id,))
    counts = {}
    for stage in stages:
        result = stage.run(ctx)
        assert result.ok, f"the {result.name} stage failed"
        counts[result.name] = result.counts
    return counts


def manual_refund_link(refund_id: int, original_id: int) -> None:
    """Link two rows by hand the way the admin does: validate, then save. The link goes
    with its rows."""
    from ledger.models import RefundLink

    link = RefundLink(refund_txn_id=refund_id, original_txn_id=original_id, method="manual")
    link.full_clean()
    link.save()


@contextmanager
def synthetic_category(name: str, *, parent: "Category | None" = None) -> Iterator["Category"]:
    from ledger.models import Category

    category = Category.objects.create(name=f"{name} {new_tag()}", parent=parent, is_spend=True)
    try:
        yield category
    finally:
        category.delete()


@contextmanager
def monthly_budget(category: "Category", month: dt.date, limit: int) -> Iterator[None]:
    from django.conf import settings

    from insights.models import Budget

    budget = Budget.objects.create(
        category=category, month=month, limit=limit, currency=settings.REPORTING_CURRENCY
    )
    try:
        yield
    finally:
        budget.delete()


@contextmanager
def synthetic_subscription(
    account: "Account", *, interval_days: int, typical_amount: int, status: str, last_seen: dt.date
) -> Iterator[Any]:
    """A subscription in the account's currency."""
    from insights.models import Subscription
    from ledger.domain.rules import fold

    subscription = Subscription.objects.create(
        merchant=fold(f"Acceptance Subscription {new_tag()}"),
        interval_days=interval_days,
        typical_amount=typical_amount,
        currency=account.currency,
        last_seen=last_seen,
        status=status,
        account=account,
    )
    try:
        yield subscription
    finally:
        subscription.delete()


def add_debt_terms(
    account: "Account",
    *,
    apr: str,
    promo_apr: str,
    promo_ends_on: dt.date,
    min_payment: int | None = None,
) -> None:
    """Terms for a card; deleted with the account by `synthetic_account`."""
    from insights.models import DebtTerms

    terms = DebtTerms(
        account=account,
        apr=Decimal(apr),
        promo_apr=Decimal(promo_apr),
        promo_ends_on=promo_ends_on,
        min_payment=min_payment,
        currency=account.currency,
    )
    terms.full_clean()
    terms.save()


@contextmanager
def synthetic_trip(*, start: dt.date, end: dt.date, countries: list[str]) -> Iterator["Trip"]:
    """A manual trip, so the trips stage never touches it. Rows are untagged on delete."""
    from ledger.models import Trip

    trip = Trip.objects.create(
        name=f"Acceptance Trip {new_tag()}",
        start=start,
        end=end,
        countries=countries,
        source=Trip.Source.MANUAL,
    )
    try:
        yield trip
    finally:
        trip.delete()


def foreign_currency() -> str:
    """An ECB-quoted currency that isn't the reporting one."""
    from django.conf import settings

    return "EUR" if settings.REPORTING_CURRENCY != "EUR" else "USD"


def ensure_current_rate(currency: str) -> None:
    """Make sure `currency` has a rate fresh enough to convert today's amounts, fetching the
    last week from Frankfurter if the cache has none."""
    from django.utils import timezone

    from connections.connectors.frankfurter import make_frankfurter_client
    from ledger.domain.fx import MAX_AGE_DAYS
    from ledger.selectors import current_rates
    from ledger.services.fx import ensure_rates

    today = timezone.localdate()
    if currency in current_rates({currency}, today):
        return
    with make_frankfurter_client() as http:
        ensure_rates(http, today - dt.timedelta(days=MAX_AGE_DAYS), today)
    assert currency in current_rates({currency}, today), f"no current {currency} rate cached"


def in_reporting(amount: int, currency: str) -> dict[str, Any]:
    """`amount` of `currency` as the API should show it in the reporting currency now."""
    from django.conf import settings
    from django.utils import timezone

    from ledger.domain.fx import to_reporting
    from ledger.selectors import current_rates

    reporting = settings.REPORTING_CURRENCY
    rates = current_rates({currency}, timezone.localdate())
    converted = to_reporting(amount, currency, rates, reporting)
    assert converted is not None, f"no current {currency} rate to check against"
    return {"amount": converted, "currency": reporting, "exponent": minor_exponent(reporting)}
