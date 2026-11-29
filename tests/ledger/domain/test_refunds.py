"""Linking a credit to the purchase it reverses (spec S4.5). Synthetic merchants only."""

from datetime import date, timedelta
from typing import Any

from ledger.domain.refunds import WINDOW_DAYS, Purchase, RefundCandidate, link_refunds

DAY = date(2026, 6, 1)


def refund(id: int, amount: int, days_after: int = 5, **over: Any) -> RefundCandidate:
    fields: dict[str, Any] = {
        "id": id,
        "account_id": 1,
        "booked_on": DAY + timedelta(days=days_after),
        "amount": amount,
        "currency": "GBP",
        "merchant": "Synth Shop",
    }
    fields.update(over)
    return RefundCandidate(**fields)


def purchase(id: int, amount: int, days_after: int = 0, **over: Any) -> Purchase:
    fields: dict[str, Any] = {
        "id": id,
        "account_id": 1,
        "booked_on": DAY + timedelta(days=days_after),
        "amount": amount,
        "currency": "GBP",
        "merchant": "Synth Shop",
        "already_refunded": 0,
    }
    fields.update(over)
    return Purchase(**fields)


def test_links_same_merchant_same_account() -> None:
    assert link_refunds([refund(10, 2000)], [purchase(1, -5000)]) == {10: 1}


def test_partial_refunds_fill_in_order() -> None:
    got = link_refunds(
        [refund(12, 100, days_after=9), refund(11, 7000, days_after=8), refund(10, 3000)],
        [purchase(1, -10000)],
    )
    assert got == {10: 1, 11: 1}


def test_already_refunded_counts_against_room() -> None:
    got = link_refunds(
        [refund(10, 3001), refund(11, 3000, days_after=6)],
        [purchase(1, -10000, already_refunded=7000)],
    )
    assert got == {11: 1}


def test_refund_larger_than_any_purchase_unlinked() -> None:
    got = link_refunds([refund(10, 5001)], [purchase(1, -5000), purchase(2, -3000, days_after=1)])
    assert got == {}


def test_refund_equal_to_purchase_links() -> None:
    assert link_refunds([refund(10, 5000)], [purchase(1, -5000)]) == {10: 1}


def test_newest_fitting_purchase_wins() -> None:
    purchases = [
        purchase(1, -9000, days_after=0),
        purchase(2, -9000, days_after=3),
        purchase(3, -1000, days_after=4),  # newest, but too small
    ]
    assert link_refunds([refund(10, 2000)], purchases) == {10: 2}


def test_tie_goes_to_higher_id() -> None:
    purchases = [purchase(7, -5000), purchase(3, -5000)]
    assert link_refunds([refund(10, 2000)], purchases) == {10: 7}
    assert link_refunds([refund(10, 2000)], list(reversed(purchases))) == {10: 7}


def test_120_days_inclusive_121_not() -> None:
    assert WINDOW_DAYS == 120
    assert link_refunds([refund(10, 100, days_after=120)], [purchase(1, -500)]) == {10: 1}
    assert link_refunds([refund(10, 100, days_after=121)], [purchase(1, -500)]) == {}


def test_same_day_links() -> None:
    assert link_refunds([refund(10, 100, days_after=0)], [purchase(1, -500)]) == {10: 1}


def test_refund_before_purchase_not_linked() -> None:
    assert link_refunds([refund(10, 100, days_after=0)], [purchase(1, -500, days_after=1)]) == {}


def test_other_account_or_currency_not_linked() -> None:
    assert link_refunds([refund(10, 100)], [purchase(1, -500, account_id=2)]) == {}
    assert link_refunds([refund(10, 100)], [purchase(1, -500, currency="EUR")]) == {}


def test_merchant_match_is_folded_exact_only() -> None:
    got = link_refunds(
        [refund(10, 100, merchant="Shop  A")], [purchase(1, -500, merchant="shop a")]
    )
    assert got == {10: 1}
    assert not link_refunds(
        [refund(10, 100, merchant="Shop A")], [purchase(1, -500, merchant="Shop A Ltd")]
    )


def test_blank_merchant_never_links() -> None:
    assert link_refunds([refund(10, 100, merchant="  ")], [purchase(1, -500, merchant="")]) == {}


def test_two_equal_refunds_of_one_purchase_only_first_links() -> None:
    got = link_refunds([refund(11, 500, days_after=6), refund(10, 500)], [purchase(1, -500)])
    assert got == {10: 1}


def test_older_refund_fills_newest_then_next_falls_back_to_older_purchase() -> None:
    purchases = [purchase(1, -4000, days_after=0), purchase(2, -4000, days_after=2)]
    got = link_refunds([refund(10, 3000), refund(11, 3000, days_after=6)], purchases)
    assert got == {10: 2, 11: 1}


def test_no_splitting_across_purchases() -> None:
    purchases = [purchase(1, -3000), purchase(2, -3000, days_after=1)]
    assert link_refunds([refund(10, 5000)], purchases) == {}


def test_input_order_does_not_matter() -> None:
    refunds = [refund(10, 3000), refund(11, 3000, days_after=6), refund(12, 100, days_after=7)]
    purchases = [purchase(1, -4000), purchase(2, -4000, days_after=2)]
    forward = link_refunds(refunds, purchases)
    assert forward == link_refunds(list(reversed(refunds)), list(reversed(purchases)))
