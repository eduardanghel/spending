"""The review inbox: one list of everything waiting on Eddie, and its resolutions (spec S4.4)."""

import datetime as dt
from collections.abc import Callable
from decimal import Decimal
from typing import Any

import pytest
from django.core.exceptions import ValidationError

from connections.models import Account, Connection, Institution
from insights.models import Subscription
from insights.selectors import (
    ReviewItem,
    cursor,
    review_count,
    review_items,
    review_unconverted,
)
from insights.services.review import resolve
from ledger.models import Category, FxRate, Transaction, TransferPair
from ledger.services.review import ReviewStale

pytestmark = pytest.mark.django_db

MakeTxn = Callable[..., Transaction]


def _cat(name: str) -> Category:
    return Category.objects.get_or_create(name=name)[0]


def _other_account() -> Account:
    inst = Institution.objects.create(name="Other Bank", country="GB", connector_type="manual")
    conn = Connection.objects.create(institution=inst, status="active")
    return Account.objects.create(
        connection=conn, external_id="acc-2", name="Synthetic savings", type="savings",
        currency="GBP",
    )  # fmt: skip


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


def _category_row(make_txn: MakeTxn, **kw: Any) -> Transaction:
    fields: dict[str, Any] = {
        "merchant": "Corner Grocer",
        "flow_kind": "spend",
        "category_review": True,
        "category_suggestion": _cat("Guess"),
        "category_confidence": Decimal("0.400"),
    }
    fields.update(kw)
    return make_txn(**fields)


def _one_of_each(make_txn: MakeTxn) -> dict[str, Any]:
    category = _category_row(make_txn, booked_on=dt.date(2026, 11, 9), amount=-450)
    ambiguous = make_txn(
        booked_on=dt.date(2026, 11, 8),
        amount=-10000,
        review_reason="transfer_ambiguous",
        needs_review=True,
        flow_kind="spend",
    )
    unmatched = make_txn(
        booked_on=dt.date(2026, 11, 7),
        amount=-2500,
        review_reason="transfer_unmatched",
        needs_review=True,
        flow_kind="spend",
    )
    new_sub = _sub(merchant="streamco", last_seen=dt.date(2026, 11, 6))
    price_sub = _sub(
        merchant="gym club",
        status=Subscription.Status.ACTIVE,
        typical_amount=3000,
        previous_amount=3000,
        price_rise_on=dt.date(2026, 11, 4),
        price_rise_pending=True,
        last_seen=dt.date(2026, 11, 4),
    )
    make_txn(booked_on=dt.date(2026, 11, 4), amount=-3500, merchant="GYM  Club", flow_kind="spend")
    return {
        "category": category,
        "transfer_ambiguous": ambiguous,
        "transfer_unmatched": unmatched,
        "subscription_new": new_sub,
        "subscription_price": price_sub,
    }


def test_items_cover_all_kinds(make_txn: MakeTxn) -> None:
    made = _one_of_each(make_txn)

    items = review_items()

    assert [i.kind for i in items] == [
        "category",
        "transfer_ambiguous",
        "transfer_unmatched",
        "subscription_new",
        "subscription_price",
    ]
    category = items[0]
    row = made["category"]
    assert category == ReviewItem(
        id=f"txn:{row.id}",
        kind="category",
        created=dt.date(2026, 11, 9),
        transaction_id=row.id,
        subscription_id=None,
        merchant="Corner Grocer",
        amount=-450,
        currency="GBP",
        suggestion_id=row.category_suggestion_id,
        confidence=Decimal("0.400"),
        amount_reporting=None,  # the row hasn't been through the FX stage
        reporting_currency="GBP",
    )
    new_sub, price_sub = items[3], items[4]
    assert new_sub == ReviewItem(
        id=f"sub:{made['subscription_new'].id}",
        kind="subscription_new",
        created=dt.date(2026, 11, 6),
        transaction_id=None,
        subscription_id=made["subscription_new"].id,
        merchant="streamco",
        amount=-999,
        currency="GBP",
        suggestion_id=None,
        confidence=None,
        amount_reporting=-999,
        reporting_currency="GBP",
    )
    assert price_sub.created == dt.date(2026, 11, 4)
    assert price_sub.amount == -3500  # the new charge, not the old typical amount
    assert price_sub.subscription_id == made["subscription_price"].id


def test_count_matches_items(make_txn: MakeTxn) -> None:
    _one_of_each(make_txn)
    # A row waiting for a category and a transfer at once is one item, not two.
    _category_row(make_txn, review_reason="transfer_unmatched", needs_review=True)
    make_txn(merchant="Settled", flow_kind="spend")  # not waiting
    _sub(merchant="old", status=Subscription.Status.ACTIVE)  # not waiting

    assert review_count() == len(review_items(limit=1000)) == 6


def test_resolve_each_kind_removes_it(make_txn: MakeTxn, account: Account) -> None:
    made = _one_of_each(make_txn)
    savings = _other_account()
    incoming = make_txn(account=savings, booked_on=dt.date(2026, 11, 8), amount=10000)

    resolve(f"txn:{made['category'].id}", "set_category", category_id=_cat("Groceries").id)
    resolve(f"txn:{made['transfer_ambiguous'].id}", "pair_with", other_id=incoming.id)
    resolve(f"txn:{made['transfer_unmatched'].id}", "set_kind", kind="spend")
    resolve(f"sub:{made['subscription_new'].id}", "confirm")
    resolve(f"sub:{made['subscription_price'].id}", "dismiss")

    assert review_items() == []
    assert review_count() == 0
    assert TransferPair.objects.filter(out_txn=made["transfer_ambiguous"]).exists()
    statuses = dict(Subscription.objects.values_list("merchant", "status"))
    assert statuses == {"streamco": "active", "gym club": "dismissed"}
    assert not Subscription.objects.filter(price_rise_pending=True).exists()


def test_dismissed_subscription_not_listed(make_txn: MakeTxn) -> None:
    _sub(merchant="gone", status=Subscription.Status.DISMISSED)
    _sub(merchant="over", status=Subscription.Status.ENDED)
    _sub(merchant="steady", status=Subscription.Status.ACTIVE)
    listed = _sub(merchant="fresh")

    assert [i.id for i in review_items()] == [f"sub:{listed.id}"]
    assert review_count() == 1


@pytest.mark.parametrize("status", [Subscription.Status.ENDED, Subscription.Status.DISMISSED])
def test_price_rise_on_finished_subscription_not_waiting(status: str) -> None:
    # A price rise flag left on an ended or dismissed series isn't a question for Eddie,
    # and confirming it must not bring the series back as active.
    sub = _sub(status=status, price_rise_pending=True, price_rise_on=dt.date(2026, 11, 5))

    assert review_items() == []
    assert review_count() == 0
    for action in ("confirm", "dismiss"):
        with pytest.raises(ReviewStale):
            resolve(f"sub:{sub.id}", action)
    sub.refresh_from_db()
    assert (sub.status, sub.price_rise_pending) == (status, True)


def test_confirm_price_rise_accepts_new_amount(make_txn: MakeTxn) -> None:
    sub = _sub(
        merchant="gym club",
        status=Subscription.Status.ACTIVE,
        typical_amount=3000,
        previous_amount=3000,
        price_rise_on=dt.date(2026, 11, 4),
        price_rise_pending=True,
    )
    make_txn(booked_on=dt.date(2026, 11, 4), amount=-3500, merchant="Gym Club", flow_kind="spend")
    # Not the new charge: another merchant, another day, or money in.
    make_txn(booked_on=dt.date(2026, 11, 4), amount=-9000, merchant="Other", flow_kind="spend")
    make_txn(booked_on=dt.date(2026, 11, 3), amount=-8000, merchant="Gym Club", flow_kind="spend")
    make_txn(booked_on=dt.date(2026, 11, 4), amount=7000, merchant="Gym Club", flow_kind="refund")

    resolve(f"sub:{sub.id}", "confirm")

    sub.refresh_from_db()
    assert sub.typical_amount == 3500
    assert sub.price_rise_pending is False
    assert sub.status == Subscription.Status.ACTIVE


def test_price_rise_without_its_charge_falls_back_to_typical() -> None:
    sub = _sub(
        merchant="gym club",
        status=Subscription.Status.ACTIVE,
        typical_amount=3000,
        price_rise_on=None,
        price_rise_pending=True,
        last_seen=dt.date(2026, 11, 2),
    )

    [item] = review_items()
    assert (item.kind, item.amount, item.created) == ("subscription_price", -3000, sub.last_seen)

    resolve(item.id, "confirm")
    sub.refresh_from_db()
    assert (sub.typical_amount, sub.price_rise_pending) == (3000, False)


def test_items_newest_first_with_stable_tiebreak(make_txn: MakeTxn) -> None:
    day = dt.date(2026, 11, 3)
    a = _category_row(make_txn, booked_on=day)
    b = _category_row(make_txn, booked_on=day)
    newest = _category_row(make_txn, booked_on=dt.date(2026, 11, 20))
    sub = _sub(last_seen=day)

    ids = [i.id for i in review_items()]

    # Same day: subscriptions before transactions, then the higher id first.
    assert ids == [f"txn:{newest.id}", f"sub:{sub.id}", f"txn:{b.id}", f"txn:{a.id}"]


def test_cursor_pages_cover_every_item_once(make_txn: MakeTxn) -> None:
    for day in (1, 1, 2, 3, 3, 3, 5):
        _category_row(make_txn, booked_on=dt.date(2026, 11, day))
    _sub(merchant="a", last_seen=dt.date(2026, 11, 3))
    _sub(merchant="b", last_seen=dt.date(2026, 11, 1))
    everything = [i.id for i in review_items(limit=1000)]

    seen: list[str] = []
    before = None
    while page := review_items(limit=3, before=before):
        seen.extend(i.id for i in page)
        before = cursor(page[-1])

    assert seen == everything
    assert len(everything) == 9


def test_cursor_survives_item_resolved_between_pages(make_txn: MakeTxn) -> None:
    rows = [_category_row(make_txn, booked_on=dt.date(2026, 11, d)) for d in (5, 4, 3, 2)]
    first = review_items(limit=2)
    assert [i.transaction_id for i in first] == [rows[0].id, rows[1].id]

    # The last item seen is resolved before the next page is asked for.
    resolve(first[-1].id, "set_category", category_id=_cat("Groceries").id)
    second = review_items(limit=2, before=cursor(first[-1]))

    assert [i.transaction_id for i in second] == [rows[2].id, rows[3].id]


@pytest.mark.parametrize(
    "bad", ["", "2026-11-01", "2026-13-01|txn:1", "2026-11-01|txn:x", "2026-11-01|foo:1", "|txn:1"]
)
def test_malformed_cursor_raises_value_error(bad: str) -> None:
    with pytest.raises(ValueError):
        review_items(before=bad)


def test_confirm_stale_subscription_raises(make_txn: MakeTxn) -> None:
    sub = _sub()
    resolve(f"sub:{sub.id}", "confirm")

    with pytest.raises(ReviewStale):
        resolve(f"sub:{sub.id}", "confirm")
    with pytest.raises(ReviewStale):
        resolve(f"sub:{sub.id}", "dismiss")
    sub.refresh_from_db()
    assert sub.status == Subscription.Status.ACTIVE


@pytest.mark.parametrize(
    ("item_id", "action"),
    [
        ("txn:{t}", "explode"),
        ("txn:{t}", "confirm"),  # a subscription action on a transaction
        ("sub:{s}", "set_category"),  # and the other way round
        ("sub:999999", "confirm"),  # gone
        ("txn:999999", "set_kind"),
        ("txn:", "set_kind"),
        ("nope:{t}", "set_kind"),
        ("txn{t}", "set_kind"),
    ],
)
def test_unknown_action_or_id_is_stale(make_txn: MakeTxn, item_id: str, action: str) -> None:
    row = _category_row(make_txn)
    sub = _sub()

    with pytest.raises(ReviewStale):
        params = {"kind": "spend"} if action == "set_kind" else {}
        resolve(item_id.format(t=row.id, s=sub.id), action, **params)

    assert review_count() == 2


def _code(error: ValidationError, field: str) -> str | None:
    return error.error_dict[field][0].code


def test_missing_params_raise_validation_error(make_txn: MakeTxn) -> None:
    row = _category_row(make_txn)
    sub = _sub()

    with pytest.raises(ValidationError) as missing:
        resolve(f"txn:{row.id}", "set_category")
    assert _code(missing.value, "category_id") == "required"
    with pytest.raises(ValidationError) as wrong_type:
        resolve(f"txn:{row.id}", "set_category", category_id="seven")
    assert _code(wrong_type.value, "category_id") == "invalid"
    with pytest.raises(ValidationError) as missing:
        resolve(f"txn:{row.id}", "pair_with")
    assert _code(missing.value, "other_id") == "required"
    with pytest.raises(ValidationError) as missing:
        resolve(f"txn:{row.id}", "set_kind")
    assert _code(missing.value, "kind") == "required"
    with pytest.raises(ValidationError) as wrong_type:
        resolve(f"txn:{row.id}", "set_kind", kind=3)
    assert _code(wrong_type.value, "kind") == "invalid"
    with pytest.raises(ValidationError) as extra:
        resolve(f"sub:{sub.id}", "confirm", surprise=1)
    assert _code(extra.value, "surprise") == "invalid"

    assert review_count() == 2


# --- reporting-currency amounts ---------------------------------------------------------

TODAY = dt.date(2026, 11, 30)


def _eur_rate(rate: str = "0.85", day: dt.date = dt.date(2026, 11, 27)) -> None:
    FxRate.objects.create(date=day, currency="EUR", quote_currency="GBP", rate=Decimal(rate))


def _by_id(**kw: Any) -> dict[str, ReviewItem]:
    return {i.id: i for i in review_items(limit=1000, today=TODAY, **kw)}


def test_transaction_item_takes_its_stored_reporting_amount(make_txn: MakeTxn) -> None:
    _eur_rate("0.50")  # a current rate the stored amount must not be recomputed from
    home = _category_row(make_txn, amount=-450, amount_reporting=-450, reporting_currency="GBP")
    away = _category_row(
        make_txn,
        amount=-1000,
        currency="EUR",
        amount_reporting=-861,
        reporting_currency="GBP",
        fx_rate=Decimal("0.861"),
        fx_source=Transaction.FxSource.ECB,
    )

    items = _by_id()
    item = items[f"txn:{home.id}"]
    assert (item.amount_reporting, item.reporting_currency) == (-450, "GBP")
    item = items[f"txn:{away.id}"]
    assert (item.amount, item.currency) == (-1000, "EUR")
    assert (item.amount_reporting, item.reporting_currency) == (-861, "GBP")


def test_unconverted_transaction_item_has_no_reporting_amount(make_txn: MakeTxn) -> None:
    _eur_rate()
    waiting = _category_row(make_txn, amount=-1000, currency="EUR")
    # Converted into an old reporting currency: that number isn't in GBP, so it isn't shown.
    stale = _category_row(
        make_txn,
        amount=-1000,
        currency="USD",
        amount_reporting=-920,
        reporting_currency="EUR",
        fx_rate=Decimal("0.92"),
        fx_source=Transaction.FxSource.ECB,
    )

    items = _by_id()
    assert items[f"txn:{waiting.id}"].amount_reporting is None
    assert items[f"txn:{stale.id}"].amount_reporting is None
    assert items[f"txn:{stale.id}"].reporting_currency == "GBP"
    assert review_unconverted(today=TODAY) == 2


def test_subscription_item_converted_at_the_current_rate() -> None:
    _eur_rate("0.80", dt.date(2026, 11, 20))
    _eur_rate("0.85")
    home = _sub(merchant="home", typical_amount=999)
    # 12.50 EUR at 0.85 is 1062.5p, which rounds half-even to 1062p.
    away = _sub(merchant="away", typical_amount=1250, currency="EUR")

    items = _by_id()
    assert items[f"sub:{home.id}"].amount_reporting == -999
    item = items[f"sub:{away.id}"]
    assert (item.amount, item.currency) == (-1250, "EUR")
    assert (item.amount_reporting, item.reporting_currency) == (-1062, "GBP")
    assert review_unconverted(today=TODAY) == 0


def test_subscription_item_without_a_fresh_rate_is_unconverted() -> None:
    _eur_rate("0.85", dt.date(2026, 11, 22))  # eight days before TODAY: too old
    sub = _sub(merchant="away", typical_amount=1250, currency="EUR")
    _sub(merchant="francs", typical_amount=900, currency="CHF")  # never quoted at all

    assert _by_id()[f"sub:{sub.id}"].amount_reporting is None
    assert review_unconverted(today=TODAY) == 2


def test_price_rise_item_converts_the_new_charge(make_txn: MakeTxn, account: Account) -> None:
    _eur_rate("0.85")
    euro = Account.objects.create(
        connection=account.connection, external_id="eur", name="Euro", type="current",
        currency="EUR",
    )  # fmt: skip
    sub = _sub(
        merchant="gym club",
        currency="EUR",
        status=Subscription.Status.ACTIVE,
        typical_amount=3000,
        previous_amount=3000,
        price_rise_on=dt.date(2026, 11, 4),
        price_rise_pending=True,
        last_seen=dt.date(2026, 11, 4),
    )
    make_txn(
        account=euro,
        booked_on=dt.date(2026, 11, 4),
        amount=-3500,
        currency="EUR",
        merchant="GYM  Club",
        flow_kind="spend",
    )

    item = _by_id()[f"sub:{sub.id}"]
    assert (item.amount, item.amount_reporting) == (-3500, -2975)
