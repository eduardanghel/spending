import random
from datetime import date, timedelta
from decimal import Decimal

from ledger.domain.transfers import Leg, Match, confidence, match_transfers

BASE = date(2026, 11, 10)


def leg(
    id: int,
    account: int,
    day: int,
    amount: int,
    currency: str = "GBP",
    reporting: int | None = None,
) -> Leg:
    return Leg(
        id=id,
        account_id=account,
        account_type="current",
        booked_on=BASE + timedelta(days=day),
        amount=amount,
        currency=currency,
        amount_reporting=amount if reporting is None else reporting,
    )


def ids(pairs: list[Match]) -> list[tuple[int, int]]:
    return [(m.out_id, m.in_id) for m in pairs]


def test_simple_pair() -> None:
    result = match_transfers([leg(1, 10, 0, -10000), leg(2, 20, 0, 10000)])
    assert ids(result.pairs) == [(1, 2)]
    assert result.pairs[0].confidence == Decimal("1.000")
    assert result.ambiguous == set()


def test_same_currency_must_match_to_the_penny() -> None:
    result = match_transfers([leg(1, 10, 0, -10000), leg(2, 20, 0, 9999)])
    assert result.pairs == []
    assert result.ambiguous == set()


def test_cross_currency_within_2_percent() -> None:
    out = leg(1, 10, 0, -50000)
    inflow = leg(2, 20, 0, 58000, "EUR", reporting=49001)
    assert ids(match_transfers([out, inflow]).pairs) == [(1, 2)]


def test_cross_currency_just_outside() -> None:
    out = leg(1, 10, 0, -50000)
    inflow = leg(2, 20, 0, 58000, "EUR", reporting=48999)
    assert match_transfers([out, inflow]).pairs == []


def test_cross_currency_band_with_a_non_gbp_reporting_currency() -> None:
    # Reporting currency EUR: amount_reporting is in EUR minor units, so the band is
    # measured there and the matcher never needs to know which currency that is.
    out = leg(1, 10, 0, -50000, "GBP", reporting=-58000)
    inside = leg(2, 20, 0, 56840, "EUR", reporting=56840)
    outside = leg(3, 20, 0, 56839, "EUR", reporting=56839)
    assert ids(match_transfers([out, inside]).pairs) == [(1, 2)]
    assert match_transfers([out, outside]).pairs == []


def test_same_currency_penny_rule_holds_in_a_non_gbp_currency() -> None:
    out = leg(1, 10, 0, -7000, "EUR")
    assert ids(match_transfers([out, leg(2, 20, 0, 7000, "EUR")]).pairs) == [(1, 2)]
    assert match_transfers([out, leg(3, 20, 0, 6999, "EUR")]).pairs == []


def test_six_days_apart_is_no_edge() -> None:
    assert match_transfers([leg(1, 10, 0, -100), leg(2, 20, 6, 100)]).pairs == []
    assert ids(match_transfers([leg(1, 10, 0, -100), leg(2, 20, 5, 100)]).pairs) == [(1, 2)]


def test_inflow_booked_before_outflow_pairs() -> None:
    assert ids(match_transfers([leg(1, 10, 2, -100), leg(2, 20, 0, 100)]).pairs) == [(1, 2)]


def test_same_account_never_pairs() -> None:
    result = match_transfers([leg(1, 10, 0, -100), leg(2, 10, 0, 100)])
    assert result.pairs == []
    assert result.ambiguous == set()


def test_zero_amount_legs_never_pair() -> None:
    assert match_transfers([leg(1, 10, 0, 0), leg(2, 20, 0, 0)]).pairs == []


def test_two_outflows_one_inflow_closest_day_wins() -> None:
    result = match_transfers([leg(1, 10, 0, -100), leg(2, 30, 2, -100), leg(3, 20, 0, 100)])
    assert ids(result.pairs) == [(1, 3)]
    assert result.ambiguous == set()  # leg 2 has no edge left


def test_rival_inflows_on_two_accounts_are_ambiguous() -> None:
    result = match_transfers([leg(1, 10, 0, -100), leg(2, 20, 0, 100), leg(3, 30, 0, 100)])
    assert result.pairs == []
    assert result.ambiguous == {1, 2, 3}


def test_interchangeable_legs_pair_by_id() -> None:
    result = match_transfers(
        [
            leg(4, 20, 0, 5000),
            leg(2, 10, 0, -5000),
            leg(3, 20, 0, 5000),
            leg(1, 10, 0, -5000),
        ]
    )
    assert ids(result.pairs) == [(1, 3), (2, 4)]
    assert result.ambiguous == set()


def test_partial_card_repayment_pairs_exact_amount() -> None:
    # A £250 repayment leaves the current account; the card shows it, plus a
    # different £300 credit on another account that must not be mistaken for it.
    result = match_transfers(
        [
            leg(1, 10, 0, -25000),
            leg(2, 20, 1, 25000),
            leg(3, 30, 1, 30000),
        ]
    )
    assert ids(result.pairs) == [(1, 2)]
    assert result.ambiguous == set()


def test_chain_resolves_after_first_acceptance() -> None:
    # Leg 2 can't pick between 3 and 4 at first. Once 1 and 3 pair off, 2-4 is the
    # only edge left and goes through.
    result = match_transfers(
        [
            leg(1, 10, 0, -100),
            leg(2, 30, 3, -100),
            leg(3, 20, 1, 100),
            leg(4, 40, 5, 100),
        ]
    )
    assert ids(result.pairs) == [(1, 3), (2, 4)]
    assert result.ambiguous == set()


def test_closer_amount_beats_closer_day_across_currencies() -> None:
    out = leg(1, 10, 0, -50000)
    near_amount = leg(2, 20, 4, 58000, "EUR", reporting=50000)
    near_day = leg(3, 30, 0, 58000, "EUR", reporting=49500)
    assert ids(match_transfers([out, near_day, near_amount]).pairs) == [(1, 2)]


def test_result_is_independent_of_input_order() -> None:
    legs = [
        leg(1, 10, 0, -100),
        leg(2, 30, 3, -100),
        leg(3, 20, 1, 100),
        leg(4, 40, 5, 100),
        leg(5, 10, 0, -5000),
        leg(6, 10, 0, -5000),
        leg(7, 20, 0, 5000),
        leg(8, 20, 0, 5000),
        leg(9, 50, 0, -900),
        leg(10, 60, 0, 900),
        leg(11, 70, 0, 900),
    ]
    expected = match_transfers(legs)
    assert ids(expected.pairs) == [(1, 3), (2, 4), (5, 7), (6, 8)]
    rng = random.Random(1234)  # noqa: S311  (a fixed seed, not security)
    for _ in range(20):
        shuffled = legs[:]
        rng.shuffle(shuffled)
        assert match_transfers(shuffled) == expected
    assert expected.ambiguous == {9, 10, 11}


def test_confidence_values() -> None:
    assert confidence(0, Decimal(0)) == Decimal("1.000")
    assert confidence(3, Decimal("0.01")) == Decimal("0.750")
    assert confidence(5, Decimal("0.02")) == Decimal("0.550")
    assert confidence(10, Decimal("0.02")) == Decimal("0.500")
    assert str(confidence(10, Decimal(0))) == "0.500"


def test_confidence_rounds_half_even_to_three_places() -> None:
    assert confidence(0, Decimal("0.00005")) == Decimal("1.000")  # 0.9995 -> even neighbour 1.000
    assert confidence(0, Decimal("0.00015")) == Decimal("0.998")  # 0.9985 -> even


def test_same_currency_ties_ignore_fx_drift_in_reporting_amounts() -> None:
    # Two exact EUR inflows a day either side of the outflow. Their reporting amounts
    # differ only because the daily rate moved, so neither is a better match.
    result = match_transfers(
        [
            leg(1, 10, 2, -10000, "EUR", reporting=-8300),
            leg(2, 20, 1, 10000, "EUR", reporting=8350),
            leg(3, 30, 3, 10000, "EUR", reporting=8290),
        ]
    )
    assert result.pairs == []
    assert result.ambiguous == {1, 2, 3}


def test_same_currency_confidence_comes_from_the_day_gap_only() -> None:
    result = match_transfers(
        [
            leg(1, 10, 0, -10000, "EUR", reporting=-8300),
            leg(2, 20, 2, 10000, "EUR", reporting=8350),
        ]
    )
    assert result.pairs == [Match(1, 2, Decimal("0.900"))]


def test_same_amount_a_day_either_side_is_ambiguous() -> None:
    result = match_transfers([leg(1, 10, 0, -100), leg(2, 20, -1, 100), leg(3, 20, 1, 100)])
    assert result.pairs == []
    assert result.ambiguous == {1, 2, 3}


def test_cross_currency_legs_worth_nothing_in_reporting_form_no_edge() -> None:
    out = leg(1, 10, 0, -1, "GBP", reporting=0)
    assert match_transfers([out, leg(2, 20, 0, 1, "EUR", reporting=0)]).pairs == []
