"""Database constraints on the data model. These guard ingest and every money total."""

import datetime as dt
from collections.abc import Callable
from decimal import Decimal

import pytest
from django.apps import apps
from django.contrib import admin
from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.db import DatabaseError, IntegrityError, connection, transaction
from django.db.models import BigIntegerField, DecimalField, FloatField, Model
from django.test import Client, RequestFactory

from connections.admin import AccountAdmin, ConnectionAdmin
from connections.models import Account, BalanceSnapshot, Connection, Institution, RawRecord
from insights.models import Budget, DebtTerms, ManualValuation, Subscription
from ledger.models import Category, FxRate, RefundLink, Rule, Transaction, TransferPair, Trip
from notify.models import Notification
from ops.models import JobRun

pytestmark = pytest.mark.django_db

MakeTxn = Callable[..., Transaction]
OUR_APPS = ("connections", "ledger", "insights", "notify", "ops")


def rejects(fn: Callable[[], object], error: type[Exception] = IntegrityError) -> None:
    """Assert the DB refuses the write, without poisoning the test transaction."""
    with pytest.raises(error), transaction.atomic():
        fn()


def our_models() -> list[type[Model]]:
    return [m for a in OUR_APPS for m in apps.get_app_config(a).get_models()]


# --- shape of the schema ------------------------------------------------------------


def test_there_are_20_models() -> None:
    assert len(our_models()) == 20


def test_jobrun_defaults() -> None:
    run = JobRun.objects.create(name=JobRun.Name.SYNC, trigger=JobRun.Trigger.MANUAL)
    assert run.status == JobRun.Status.RUNNING
    assert run.stages == []
    assert run.started_at is not None
    assert run.finished_at is None


def test_no_float_fields_anywhere() -> None:
    for model in our_models():
        for field in model._meta.get_fields():
            assert not isinstance(field, FloatField), f"{model.__name__}.{field.name}"


def test_money_columns_are_bigint_with_a_currency() -> None:
    money = {
        BalanceSnapshot: ["amount", "amount_reporting"],
        Transaction: ["amount", "amount_reporting"],
        Subscription: ["typical_amount"],
        ManualValuation: ["amount"],
        DebtTerms: ["min_payment"],
        Budget: ["limit"],
        Rule: ["match_amount_min", "match_amount_max"],
    }
    for model, fields in money.items():
        for name in fields:
            assert isinstance(model._meta.get_field(name), BigIntegerField), name
        if model is not Rule:  # a rule matches the transaction's own currency
            currency = model._meta.get_field("currency")
            assert currency.max_length == 3  # type: ignore[union-attr]


def test_fx_rates_are_decimal() -> None:
    assert isinstance(FxRate._meta.get_field("rate"), DecimalField)
    assert isinstance(Transaction._meta.get_field("fx_rate"), DecimalField)


def test_transaction_indexes_exist_in_postgres() -> None:
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT indexname, indexdef FROM pg_indexes WHERE tablename = %s",
            [Transaction._meta.db_table],
        )
        indexes = dict(cursor.fetchall())
    assert "(account_id, booked_on)" in indexes["txn_account_booked_on"]
    assert "WHERE needs_review" in indexes["txn_needs_review"]
    assert "UNIQUE" in indexes["txn_unique_external_id"]
    assert "WHERE (external_id IS NOT NULL)" in indexes["txn_unique_external_id"]
    assert "UNIQUE" in indexes["txn_unique_dedupe"]


def test_rawrecord_content_hash_index_exists_in_postgres() -> None:
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT indexname, indexdef FROM pg_indexes WHERE tablename = %s",
            [RawRecord._meta.db_table],
        )
        indexes = dict(cursor.fetchall())
    assert "(kind, content_hash)" in indexes["rawrecord_kind_content_hash"]


# --- Transaction --------------------------------------------------------------------


def test_duplicate_external_id_on_same_account_rejected(make_txn: MakeTxn) -> None:
    make_txn(external_id="tx-1")
    rejects(lambda: make_txn(external_id="tx-1"))


def test_same_external_id_on_another_account_allowed(make_txn: MakeTxn, account: Account) -> None:
    other = Account.objects.create(
        connection=account.connection,
        external_id="acc-2",
        name="Synthetic card",
        type="card",
        currency="GBP",
    )
    make_txn(external_id="tx-1")
    make_txn(external_id="tx-1", account=other)
    assert Transaction.objects.filter(external_id="tx-1").count() == 2


def test_many_transactions_without_external_id_allowed(make_txn: MakeTxn) -> None:
    make_txn(external_id=None)
    make_txn(external_id=None)
    assert Transaction.objects.filter(external_id__isnull=True).count() == 2


def test_empty_external_id_rejected(make_txn: MakeTxn) -> None:
    # "" would slip past the partial unique index and silently allow duplicates.
    rejects(lambda: make_txn(external_id=""))


def test_duplicate_dedupe_hash_on_same_account_rejected(make_txn: MakeTxn) -> None:
    make_txn(dedupe_hash="abc")
    rejects(lambda: make_txn(dedupe_hash="abc", external_id="different"))


def test_same_dedupe_hash_on_another_account_allowed(make_txn: MakeTxn, account: Account) -> None:
    other = Account.objects.create(
        connection=account.connection, external_id="acc-2", name="x", type="card", currency="GBP"
    )
    make_txn(dedupe_hash="abc")
    make_txn(dedupe_hash="abc", account=other)


def test_empty_dedupe_hash_rejected(make_txn: MakeTxn) -> None:
    rejects(lambda: make_txn(dedupe_hash=""))


@pytest.mark.parametrize("currency", ["gbp", "GB", "GBPX", "", "12A"])
def test_bad_currency_code_rejected(make_txn: MakeTxn, currency: str) -> None:
    # Too-long codes fail as DataError (varchar(3)), the rest via the check constraint.
    rejects(lambda: make_txn(currency=currency), DatabaseError)


def test_original_amount_and_currency_are_kept_together(make_txn: MakeTxn) -> None:
    txn = make_txn(currency="CHF", amount=-500, original_amount=-540, original_currency="EUR")
    txn.refresh_from_db()
    assert (txn.original_amount, txn.original_currency) == (-540, "EUR")
    plain = make_txn(dedupe_hash="plain", external_id="plain")
    assert (plain.original_amount, plain.original_currency) == (None, "")


def test_original_amount_without_currency_rejected(make_txn: MakeTxn) -> None:
    rejects(lambda: make_txn(original_amount=-540))


def test_original_currency_without_amount_rejected(make_txn: MakeTxn) -> None:
    rejects(lambda: make_txn(original_currency="EUR"))


def test_original_currency_must_differ_from_the_accounts(make_txn: MakeTxn) -> None:
    rejects(lambda: make_txn(currency="EUR", original_amount=-540, original_currency="EUR"))


def test_original_amount_must_have_the_same_sign(make_txn: MakeTxn) -> None:
    rejects(lambda: make_txn(amount=-500, original_amount=540, original_currency="EUR"))
    rejects(lambda: make_txn(amount=500, original_amount=-540, original_currency="EUR"))


def test_zero_amount_may_have_a_zero_original(make_txn: MakeTxn) -> None:
    make_txn(amount=0, original_amount=0, original_currency="EUR")


def test_bad_original_currency_rejected(make_txn: MakeTxn) -> None:
    rejects(lambda: make_txn(original_amount=-540, original_currency="XXX1"), DatabaseError)
    rejects(lambda: make_txn(original_amount=-540, original_currency="eur"), DatabaseError)


@pytest.mark.parametrize("rate", [Decimal(0), Decimal("-1.2")])
def test_non_positive_txn_fx_rate_rejected(make_txn: MakeTxn, rate: Decimal) -> None:
    rejects(lambda: make_txn(currency="EUR", fx_rate=rate))


def test_txn_fx_rate_keeps_decimal_precision(make_txn: MakeTxn) -> None:
    txn = make_txn(
        currency="EUR",
        amount=-1000,
        amount_reporting=-857,
        reporting_currency="GBP",
        fx_rate=Decimal("0.8571234567"),
        fx_source="ecb",
    )
    txn.refresh_from_db()
    assert txn.fx_rate == Decimal("0.8571234567")


def test_large_amounts_fit(make_txn: MakeTxn) -> None:
    # 10 billion yen-ish values must not overflow a 32-bit column.
    txn = make_txn(amount=-(10**12), currency="JPY")
    txn.refresh_from_db()
    assert txn.amount == -(10**12)


def test_account_with_transactions_cannot_be_deleted(make_txn: MakeTxn, account: Account) -> None:
    make_txn()
    with pytest.raises(Exception, match="protected"), transaction.atomic():
        account.delete()


# --- TransferPair / RefundLink ------------------------------------------------------


def test_transfer_pair_legs_must_differ(make_txn: MakeTxn) -> None:
    t = make_txn()
    rejects(lambda: TransferPair.objects.create(out_txn=t, in_txn=t, confidence=1, method="auto"))


def test_transaction_is_in_at_most_one_transfer_as_out_leg(make_txn: MakeTxn) -> None:
    out, in1, in2 = make_txn(), make_txn(amount=1234), make_txn(amount=1234)
    TransferPair.objects.create(out_txn=out, in_txn=in1, confidence=Decimal("0.9"), method="auto")
    rejects(
        lambda: TransferPair.objects.create(
            out_txn=out, in_txn=in2, confidence=Decimal("0.9"), method="auto"
        )
    )


def test_transaction_is_in_at_most_one_transfer_as_in_leg(make_txn: MakeTxn) -> None:
    out1, out2, inn = make_txn(), make_txn(), make_txn(amount=1234)
    TransferPair.objects.create(out_txn=out1, in_txn=inn, confidence=1, method="auto")
    rejects(
        lambda: TransferPair.objects.create(out_txn=out2, in_txn=inn, confidence=1, method="auto")
    )


@pytest.mark.parametrize("confidence", [Decimal("-0.001"), Decimal("1.001")])
def test_transfer_confidence_bounded(make_txn: MakeTxn, confidence: Decimal) -> None:
    a, b = make_txn(), make_txn(amount=1234)
    rejects(
        lambda: TransferPair.objects.create(
            out_txn=a, in_txn=b, confidence=confidence, method="manual"
        )
    )


def test_refund_cannot_link_to_itself(make_txn: MakeTxn) -> None:
    t = make_txn()
    rejects(lambda: RefundLink.objects.create(refund_txn=t, original_txn=t))


def test_refund_links_to_one_original_but_original_can_have_many(make_txn: MakeTxn) -> None:
    original, r1, r2 = make_txn(), make_txn(amount=500), make_txn(amount=300)
    RefundLink.objects.create(refund_txn=r1, original_txn=original)
    RefundLink.objects.create(refund_txn=r2, original_txn=original)
    assert original.refunds.count() == 2
    rejects(lambda: RefundLink.objects.create(refund_txn=r1, original_txn=make_txn()))


# --- connections --------------------------------------------------------------------


def test_duplicate_account_external_id_per_connection_rejected(account: Account) -> None:
    rejects(
        lambda: Account.objects.create(
            connection=account.connection,
            external_id=account.external_id,
            name="dupe",
            type="current",
            currency="GBP",
        )
    )


def test_one_balance_snapshot_per_account_per_day(account: Account) -> None:
    day = dt.date(2026, 11, 1)
    BalanceSnapshot.objects.create(account=account, as_of=day, amount=100, currency="GBP")
    rejects(
        lambda: BalanceSnapshot.objects.create(
            account=account, as_of=day, amount=200, currency="GBP"
        )
    )


def test_identical_raw_payload_stored_once(account: Account) -> None:
    conn = account.connection
    now = dt.datetime(2026, 11, 1, tzinfo=dt.UTC)
    RawRecord.objects.create(
        connection=conn, kind="transactions", payload={}, fetched_at=now, hash="h"
    )
    rejects(
        lambda: RawRecord.objects.create(
            connection=conn, kind="transactions", payload={}, fetched_at=now, hash="h"
        )
    )


def test_institution_in_use_cannot_be_deleted(account: Account) -> None:
    with pytest.raises(Exception, match="protected"), transaction.atomic():
        account.connection.institution.delete()


# --- ledger reference data ----------------------------------------------------------


def _rate(currency: str = "EUR", quote: str = "GBP", rate: str = "0.86") -> FxRate:
    return FxRate.objects.create(
        date=dt.date(2026, 11, 1), currency=currency, quote_currency=quote, rate=Decimal(rate)
    )


def test_one_fx_rate_per_currency_pair_per_day() -> None:
    _rate()
    rejects(lambda: _rate(rate="0.87"))
    _rate(quote="CHF", rate="0.95")  # the same day, another reporting currency


def test_fx_rate_must_be_positive() -> None:
    rejects(lambda: _rate(rate="0"))


def test_fx_rate_needs_two_different_iso_currencies() -> None:
    rejects(lambda: _rate(currency="EUR", quote="EUR", rate="1"))
    rejects(lambda: _rate(quote="gbp"))


def test_trip_cannot_end_before_it_starts() -> None:
    rejects(
        lambda: Trip.objects.create(name="x", start=dt.date(2026, 9, 5), end=dt.date(2026, 9, 4))
    )


def test_open_trip_allowed() -> None:
    trip = Trip.objects.create(name="Japan, Sep 2026", start=dt.date(2026, 9, 5), countries=["JP"])
    trip.refresh_from_db()
    assert trip.end is None and trip.countries == ["JP"]


def test_duplicate_top_level_category_rejected() -> None:
    rejects(lambda: Category.objects.create(name="Groceries"))


def test_duplicate_child_category_rejected() -> None:
    parent = Category.objects.get(name="Groceries", parent=None)
    rejects(lambda: Category.objects.create(name="Supermarket", parent=parent))


def test_category_tree_is_at_most_two_levels() -> None:
    child = Category.objects.get(name="Supermarket")
    with pytest.raises(ValidationError):
        Category(name="Too deep", parent=child).full_clean()


def test_rule_amount_range_must_be_ordered() -> None:
    cat = Category.objects.get(name="Supermarket")
    rejects(
        lambda: Rule.objects.create(set_category=cat, match_amount_min=100, match_amount_max=-100)
    )


def test_rule_must_set_something() -> None:
    rejects(lambda: Rule.objects.create(match_merchant_regex="TESCO"))


def test_rule_must_match_something() -> None:
    rejects(lambda: Rule.objects.create(set_flow_kind="spend"))


def test_rule_regex_validated() -> None:
    rule = Rule(match_merchant_regex="(unclosed", set_flow_kind="spend")
    with pytest.raises(ValidationError, match="Invalid regex"):
        rule.full_clean()


# --- insights -----------------------------------------------------------------------


def test_one_budget_per_category_per_month() -> None:
    cat = Category.objects.get(name="Groceries", parent=None)
    Budget.objects.create(category=cat, month=dt.date(2026, 11, 1), limit=30000, currency="GBP")
    rejects(
        lambda: Budget.objects.create(
            category=cat, month=dt.date(2026, 11, 1), limit=1, currency="GBP"
        )
    )


def test_budget_month_must_be_first_of_month() -> None:
    cat = Category.objects.get(name="Groceries", parent=None)
    rejects(
        lambda: Budget.objects.create(
            category=cat, month=dt.date(2026, 11, 2), limit=1, currency="GBP"
        )
    )


def test_budget_limit_cannot_be_negative() -> None:
    cat = Category.objects.get(name="Groceries", parent=None)
    rejects(
        lambda: Budget.objects.create(
            category=cat, month=dt.date(2026, 11, 1), limit=-1, currency="GBP"
        )
    )


def test_one_manual_valuation_per_account_per_day(account: Account) -> None:
    day = dt.date(2026, 11, 1)
    ManualValuation.objects.create(account=account, as_of=day, amount=1, currency="GBP")
    rejects(
        lambda: ManualValuation.objects.create(account=account, as_of=day, amount=2, currency="GBP")
    )


def test_one_debt_terms_per_account(account: Account) -> None:
    DebtTerms.objects.create(account=account, apr=Decimal("24.9"), currency="GBP")
    rejects(lambda: DebtTerms.objects.create(account=account, currency="GBP"))


def test_debt_apr_cannot_be_negative(account: Account) -> None:
    rejects(lambda: DebtTerms.objects.create(account=account, apr=Decimal("-1"), currency="GBP"))


def test_subscription_interval_must_be_positive() -> None:
    rejects(
        lambda: Subscription.objects.create(
            merchant="x",
            interval_days=0,
            typical_amount=-999,
            currency="GBP",
            last_seen=dt.date(2026, 11, 1),
        )
    )


# --- notify -------------------------------------------------------------------------


def test_notification_dedupe_key_is_unique() -> None:
    Notification.objects.create(type="budget_threshold", dedupe_key="budget:12:2026-11:80")
    rejects(
        lambda: Notification.objects.create(
            type="budget_threshold", dedupe_key="budget:12:2026-11:80"
        )
    )


# --- seed data ----------------------------------------------------------------------


def test_no_providers_are_seeded() -> None:
    # Providers are data (issue #91): a fresh database holds no institutions, so no
    # code path can depend on a particular provider being there.
    assert not Institution.objects.exists()


def test_category_tree_seeded_two_levels() -> None:
    tops = Category.objects.filter(parent=None)
    assert 10 <= tops.count() <= 16
    for top in tops:
        assert top.children.exists(), top.name
        assert not Category.objects.filter(parent__parent=top).exists()
        # Children inherit is_spend, so totals can't disagree between levels.
        assert set(top.children.values_list("is_spend", flat=True)) == {top.is_spend}


@pytest.mark.parametrize("name", ["Saving & investing", "Transfers", "Income"])
def test_non_spend_categories(name: str) -> None:
    assert Category.objects.get(name=name, parent=None).is_spend is False


def test_spend_categories_are_spend() -> None:
    assert Category.objects.get(name="Groceries", parent=None).is_spend is True


# --- admin --------------------------------------------------------------------------


def test_every_model_is_registered_in_admin() -> None:
    missing = [m.__name__ for m in our_models() if not admin.site.is_registered(m)]
    assert missing == []


def test_every_admin_changelist_renders(client: Client, make_txn: MakeTxn) -> None:
    make_txn(external_id="tx-1", needs_review=True)
    user = User.objects.create_superuser("admin", "admin@example.invalid", "pw")
    client.force_login(user)
    for model in our_models():
        url = f"/admin/{model._meta.app_label}/{model._meta.model_name}/"
        assert client.get(url).status_code == 200, url


# --- reporting-currency amount consistency -------------------------------------------
# The reporting currency is a setting (GBP today), so none of these rules may name one.


@pytest.mark.parametrize("reporting", ["GBP", "EUR", "JPY"])
def test_same_currency_txn_reporting_amount_must_equal_amount(
    make_txn: MakeTxn, reporting: str
) -> None:
    rejects(
        lambda: make_txn(
            currency=reporting, amount=-500, amount_reporting=-499, reporting_currency=reporting
        )
    )
    make_txn(currency=reporting, amount=-500, amount_reporting=-500, reporting_currency=reporting)


def test_same_currency_txn_cannot_have_fx_rate(make_txn: MakeTxn) -> None:
    rejects(
        lambda: make_txn(
            currency="EUR",
            amount=-500,
            amount_reporting=-500,
            reporting_currency="EUR",
            fx_rate=Decimal("1.1"),
            fx_source="ecb",
        )
    )


def test_unconverted_txn_has_no_rate_or_source(make_txn: MakeTxn) -> None:
    rejects(lambda: make_txn(currency="GBP", amount=-500, fx_rate=Decimal("1.1")))
    rejects(lambda: make_txn(currency="EUR", amount=-500, fx_source="ecb"))
    make_txn(currency="EUR", amount=-500)


def test_reporting_amount_and_currency_are_set_together(make_txn: MakeTxn) -> None:
    rejects(lambda: make_txn(currency="GBP", amount=-500, amount_reporting=-500))
    rejects(lambda: make_txn(currency="GBP", amount=-500, reporting_currency="GBP"))
    rejects(
        lambda: make_txn(
            currency="GBP", amount=-500, amount_reporting=-500, reporting_currency="gbp"
        )
    )


def test_fx_source_none_only_when_already_in_the_reporting_currency(make_txn: MakeTxn) -> None:
    rejects(
        lambda: make_txn(
            currency="EUR",
            amount=-500,
            amount_reporting=-420,
            reporting_currency="GBP",
            fx_source="none",
        )
    )
    make_txn(
        currency="EUR",
        amount=-500,
        amount_reporting=-500,
        reporting_currency="EUR",
        fx_source="none",
    )


def test_converted_txn_needs_rate_and_source(make_txn: MakeTxn) -> None:
    def make(**extra: object) -> object:
        return make_txn(
            currency="EUR", amount=-500, amount_reporting=-420, reporting_currency="GBP", **extra
        )

    rejects(lambda: make())
    rejects(lambda: make(fx_rate=Decimal("0.84")))
    rejects(lambda: make(fx_rate=Decimal("0.84"), fx_source="xyz"))
    make(fx_rate=Decimal("0.84"), fx_source="ecb")
    # GBP converted into a EUR reporting currency follows the same rules.
    make_txn(
        currency="GBP",
        amount=-420,
        amount_reporting=-500,
        reporting_currency="EUR",
        fx_rate=Decimal("1.19"),
        fx_source="ecb",
    )


def test_reporting_sign_must_match(make_txn: MakeTxn) -> None:
    def make(amount: int, converted: int) -> object:
        return make_txn(
            currency="EUR",
            amount=amount,
            amount_reporting=converted,
            reporting_currency="GBP",
            fx_rate=Decimal("0.84"),
            fx_source="ecb",
        )

    rejects(lambda: make(-500, 420))
    rejects(lambda: make(500, -420))
    make(-1, 0)


@pytest.mark.parametrize("country", ["gb", "G", "1A", " B"])
def test_txn_country_must_be_two_letters(make_txn: MakeTxn, country: str) -> None:
    rejects(lambda: make_txn(country=country))


def test_txn_country_blank_allowed(make_txn: MakeTxn) -> None:
    make_txn(country="")
    make_txn(country="GB")


def _snapshot(account: Account, day: int, **fields: object) -> BalanceSnapshot:
    return BalanceSnapshot.objects.create(
        account=account, as_of=dt.date(2026, 11, day), amount=100, **fields
    )


@pytest.mark.parametrize("reporting", ["GBP", "CHF"])
def test_same_currency_balance_reporting_amount_must_equal_amount(
    account: Account, reporting: str
) -> None:
    rejects(
        lambda: _snapshot(
            account, 1, currency=reporting, amount_reporting=99, reporting_currency=reporting
        )
    )


def test_balance_snapshot_reporting_amount_accepted_when_consistent(account: Account) -> None:
    _snapshot(account, 1, currency="GBP", amount_reporting=100, reporting_currency="GBP")
    _snapshot(account, 2, currency="EUR", amount_reporting=84, reporting_currency="GBP")
    _snapshot(account, 3, currency="EUR")


def test_balance_snapshot_reporting_amount_and_currency_set_together(account: Account) -> None:
    rejects(lambda: _snapshot(account, 1, currency="EUR", amount_reporting=84))
    rejects(lambda: _snapshot(account, 2, currency="EUR", reporting_currency="GBP"))


def test_institution_country_must_be_two_letters() -> None:
    rejects(
        lambda: Institution.objects.create(name="Nowhere", country="G1", connector_type="manual")
    )
    rejects(
        lambda: Institution.objects.create(name="Nowhere", country="gb", connector_type="manual")
    )


# --- cross-row validators -----------------------------------------------------------


@pytest.fixture
def other_account(account: Account) -> Account:
    return Account.objects.create(
        connection=account.connection,
        external_id="acc-2",
        name="Synthetic savings",
        type="savings",
        currency="GBP",
    )


def test_transfer_pair_clean_rejects_same_account(make_txn: MakeTxn) -> None:
    out, into = make_txn(amount=-5000), make_txn(amount=5000)
    pair = TransferPair(out_txn=out, in_txn=into, confidence=Decimal("0.9"), method="auto")
    with pytest.raises(ValidationError) as exc:
        pair.full_clean()
    assert exc.value.messages == ["A transfer's two legs must be on different accounts."]


def test_transfer_pair_clean_accepts_valid_pair(make_txn: MakeTxn, other_account: Account) -> None:
    out = make_txn(amount=-5000)
    into = make_txn(amount=5000, account=other_account)
    TransferPair(out_txn=out, in_txn=into, confidence=Decimal("0.9"), method="auto").full_clean()


def test_transfer_pair_clean_with_missing_leg_reports_field(make_txn: MakeTxn) -> None:
    pair = TransferPair(out_txn=make_txn(), confidence=Decimal("0.9"), method="auto")
    with pytest.raises(ValidationError) as exc:
        pair.full_clean()
    assert "in_txn" in exc.value.message_dict


def test_refund_link_clean_rejects_wrong_signs(make_txn: MakeTxn) -> None:
    with pytest.raises(ValidationError) as exc:
        RefundLink(refund_txn=make_txn(amount=-500), original_txn=make_txn()).full_clean()
    assert exc.value.messages == ["A refund must be a credit (positive amount)."]
    with pytest.raises(ValidationError) as exc:
        RefundLink(refund_txn=make_txn(amount=500), original_txn=make_txn(amount=2000)).full_clean()
    assert exc.value.messages == [
        "The original purchase of a refund must be a debit (negative amount)."
    ]
    RefundLink(refund_txn=make_txn(amount=500), original_txn=make_txn()).full_clean()


def test_refund_link_clean_with_missing_leg_reports_field(make_txn: MakeTxn) -> None:
    with pytest.raises(ValidationError) as exc:
        RefundLink(refund_txn=make_txn(amount=500)).full_clean()
    assert "original_txn" in exc.value.message_dict


def test_child_category_must_match_parent_is_spend() -> None:
    transfers = Category.objects.get(name="Transfers", parent=None)
    child = Category(name="Bogus child", parent=transfers, is_spend=True)
    with pytest.raises(ValidationError) as exc:
        child.full_clean()
    assert "parent" in exc.value.message_dict
    Category(name="Fine child", parent=transfers, is_spend=False).full_clean()


def test_parent_is_spend_change_rejected_while_children_disagree() -> None:
    parent = Category.objects.get(name="Transfers", parent=None)
    assert parent.children.exists()
    parent.is_spend = True
    with pytest.raises(ValidationError) as exc:
        parent.full_clean()
    assert "is_spend" in exc.value.message_dict

    childless = Category.objects.create(name="Childless", is_spend=True)
    childless.is_spend = False
    childless.full_clean()


def test_set_branch_is_spend_flips_parent_and_children() -> None:
    parent = Category.objects.get(name="Transfers", parent=None)
    assert parent.children.exists()
    parent.set_branch_is_spend(True)
    parent = Category.objects.get(pk=parent.pk)
    assert parent.is_spend is True
    children = list(parent.children.all())
    assert children
    for category in [parent, *children]:
        assert category.is_spend is True
        category.full_clean()


def test_set_branch_is_spend_rejects_a_child() -> None:
    child = Category.objects.filter(parent__isnull=False).first()
    assert child is not None
    with pytest.raises(ValueError):
        child.set_branch_is_spend(not child.is_spend)


def test_seeded_children_match_parent_is_spend() -> None:
    for child in Category.objects.filter(parent__isnull=False).select_related("parent"):
        assert child.parent is not None
        assert child.is_spend == child.parent.is_spend, str(child)
        child.full_clean()


# --- M2 schema ----------------------------------------------------------------------


def test_connection_external_id_unique_per_institution() -> None:
    bank_a = Institution.objects.create(name="Synthetic A", country="GB", connector_type="banksync")
    bank_b = Institution.objects.create(name="Synthetic B", country="GB", connector_type="banksync")
    Connection.objects.create(institution=bank_a)
    Connection.objects.create(institution=bank_a)  # blanks never clash
    Connection.objects.create(institution=bank_a, external_id="b-1")
    rejects(lambda: Connection.objects.create(institution=bank_a, external_id="b-1"))
    Connection.objects.create(institution=bank_b, external_id="b-1")


def test_review_reason_defaults_blank_and_flow_kind_unlocked(make_txn: MakeTxn) -> None:
    txn = make_txn()
    assert txn.review_reason == ""
    assert txn.flow_kind_locked is False
    assert Transaction.ReviewReason.TRANSFER_AMBIGUOUS.value == "transfer_ambiguous"
    assert Transaction.ReviewReason.TRANSFER_UNMATCHED.value == "transfer_unmatched"


def test_new_nullable_columns_default_to_null(account: Account) -> None:
    assert account.history_start is None
    raw = RawRecord.objects.create(
        connection=account.connection,
        kind="accounts",
        payload={},
        fetched_at=dt.datetime(2026, 11, 1, tzinfo=dt.UTC),
        hash="h",
    )
    assert raw.normalised_at is None


def test_jobrun_can_be_skipped() -> None:
    run = JobRun.objects.create(
        name=JobRun.Name.SYNC, trigger=JobRun.Trigger.MANUAL, status=JobRun.Status.SKIPPED
    )
    assert run.status == "skipped"


def test_admin_edits_connection_external_id_and_account_type(rf: RequestFactory) -> None:
    request = rf.get("/")
    request.user = User.objects.create_superuser("root", password="x")  # noqa: S106
    conn = ConnectionAdmin(Connection, admin.site)
    assert "external_id" in conn.get_fields(request)
    assert "external_id" in conn.list_display
    assert "external_id" not in conn.get_readonly_fields(request)
    acct = AccountAdmin(Account, admin.site)
    assert {"type", "is_active"} <= set(acct.get_fields(request))
    assert not {"type", "is_active"} & set(acct.get_readonly_fields(request))


def test_old_release_inserts_without_new_columns(account: Account) -> None:
    """New code goes live before migrations finish, so old-code INSERTs must still work."""
    with connection.cursor() as cursor:
        cursor.execute(
            "INSERT INTO connections_connection (institution_id, status, consent_expires_at,"
            " secret_ref, last_synced_at, last_error, created_at, updated_at)"
            " SELECT id, 'pending', NULL, '', NULL, '', now(), now()"
            " FROM connections_institution LIMIT 1"
        )
        cursor.execute(
            "INSERT INTO ledger_transaction (account_id, dedupe_hash, booked_on, amount, currency,"
            " fx_source, merchant, description, country, mcc, status, flow_kind, needs_review,"
            " created_at, updated_at)"
            " VALUES (%s, 'raw-1', '2026-11-01', -100, 'GBP', '', '', '', '', '', 'booked', '',"
            " false, now(), now())",
            [account.pk],
        )
    txn = Transaction.objects.get(dedupe_hash="raw-1")
    assert (txn.review_reason, txn.flow_kind_locked) == ("", False)
    assert Connection.objects.filter(external_id="").exists()


def test_clean_dangling_leg_is_validation_error(make_txn: MakeTxn) -> None:
    real = make_txn()
    missing = real.pk + 1000
    with pytest.raises(ValidationError) as exc:
        TransferPair(out_txn_id=real.pk, in_txn_id=missing).clean()
    assert list(exc.value.message_dict) == ["in_txn"]
    with pytest.raises(ValidationError) as exc:
        TransferPair(out_txn_id=missing, in_txn_id=missing + 1).clean()
    assert set(exc.value.message_dict) == {"out_txn", "in_txn"}
    with pytest.raises(ValidationError) as exc:
        RefundLink(refund_txn_id=missing, original_txn_id=real.pk).clean()
    assert list(exc.value.message_dict) == ["refund_txn"]
    with pytest.raises(ValidationError) as exc:
        RefundLink(refund_txn_id=real.pk, original_txn_id=missing).clean()
    assert list(exc.value.message_dict) == ["original_txn"]
