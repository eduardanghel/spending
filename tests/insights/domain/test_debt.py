from datetime import date
from decimal import Decimal

from insights.domain import debt
from insights.domain.debt import MAX_MONTHS, Terms, project

TODAY = date(2026, 1, 15)


def terms(
    apr: str | None = None,
    promo_apr: str | None = None,
    promo_ends_on: date | None = None,
    min_payment: int | None = None,
) -> Terms:
    return Terms(
        apr=Decimal(apr) if apr is not None else None,
        promo_apr=Decimal(promo_apr) if promo_apr is not None else None,
        promo_ends_on=promo_ends_on,
        min_payment=min_payment,
    )


def test_zero_rate_is_balance_over_payment() -> None:
    p = project(100000, terms("0"), 10000, today=TODAY)
    assert p.months == 10
    assert p.payoff_on == date(2026, 11, 15)
    assert p.total_interest == 0
    assert p.balance_at_promo_end is None


def test_promo_then_apr() -> None:
    """Owed 100000, 0% promo to 2026-03-15 (two month ends), then 12.000% APR, 30000 a month.

    m1 (15 Feb, promo): interest 0, balance 70000.
    m2 (15 Mar, promo): interest 0, balance 40000.
    m3 (15 Apr, apr): interest 40000 * 12 / 1200 = 400, balance 40400 - 30000 = 10400.
    m4 (15 May, apr): interest 10400 * 12 / 1200 = 104, 10504 - 30000 < 0, paid.
    So months 4, balance at promo end 40000, total interest 400 + 104 = 504.
    """
    p = project(100000, terms("12.000", "0", date(2026, 3, 15)), 30000, today=TODAY)
    assert p.months == 4
    assert p.payoff_on == date(2026, 5, 15)
    assert p.balance_at_promo_end == 40000
    assert p.total_interest == 504


def test_payment_not_above_interest_never() -> None:
    p = project(100000, terms("12"), 1000, today=TODAY)  # interest is 1000 a month
    assert p.payoff_on is None
    assert p.months is None
    p2 = project(100000, terms("12"), 2000, today=TODAY)
    assert p2.months is not None


def test_cap_600_months() -> None:
    p = project(60000, terms("0"), 100, today=TODAY)
    assert p.months == MAX_MONTHS
    assert p.payoff_on == date(2076, 1, 15)
    never = project(60001, terms("0"), 100, today=TODAY)
    assert never.payoff_on is None
    assert never.months is None


def test_interest_rounded_half_even_each_month() -> None:
    down = project(1050, terms("12"), 2000, today=TODAY)  # 10.5 -> 10
    up = project(1150, terms("12"), 2000, today=TODAY)  # 11.5 -> 12
    assert down.total_interest == 10
    assert up.total_interest == 12


def test_promo_warning_60_yes_61_no() -> None:
    assert debt.promo_warning(terms(promo_ends_on=date(2026, 3, 16)), TODAY)  # 60 days
    assert not debt.promo_warning(terms(promo_ends_on=date(2026, 3, 17)), TODAY)  # 61
    assert debt.promo_warning(terms(promo_ends_on=TODAY), TODAY)
    assert not debt.promo_warning(terms(promo_ends_on=date(2026, 1, 14)), TODAY)
    assert not debt.promo_warning(terms(), TODAY)


def test_rate_none_when_balance_not_falling() -> None:
    assert debt.monthly_rate([5000, 5000, 5000]) is None
    assert debt.monthly_rate([5000, 5500, 6000]) is None
    assert debt.monthly_rate([5000]) is None
    assert debt.monthly_rate([]) is None
    assert debt.monthly_rate([9000, 8000, 7000, 6000]) == 1000
    assert debt.monthly_rate([1000, 500, 0]) == 500
    assert debt.monthly_rate([100, 97, 94, 91, 90]) == 2  # 10 / 4 = 2.5, half even gives 2


def test_min_payment_used_without_history() -> None:
    assert debt.repayment([], 2500) == 2500
    assert debt.repayment([8000], 2500) == 2500
    assert debt.repayment([], None) is None
    assert debt.repayment([9000, 8000], 2500) == 1000
    assert debt.repayment([8000, 8000], 2500) is None


def test_month_end_clamping_from_31_jan() -> None:
    assert debt.add_months(date(2027, 1, 31), 1) == date(2027, 2, 28)
    assert debt.add_months(date(2028, 1, 31), 1) == date(2028, 2, 29)
    assert debt.add_months(date(2027, 1, 31), 2) == date(2027, 3, 31)
    assert debt.add_months(date(2026, 11, 30), 3) == date(2027, 2, 28)
    assert debt.add_months(date(2026, 12, 15), 13) == date(2028, 1, 15)
    p = project(20000, terms("0"), 10000, today=date(2027, 1, 31))
    assert p.payoff_on == date(2027, 3, 31)  # not chained through 28 Feb


def test_promo_ending_before_first_month_end() -> None:
    p = project(100000, terms("12", "0", date(2026, 1, 20)), 30000, today=TODAY)
    assert p.balance_at_promo_end == 100000
    assert p.total_interest == 2248  # 1000 + 710 + 417 + 121, all at the final apr
    assert p.months == 4


def test_promo_already_over_is_ignored() -> None:
    p = project(100000, terms("0", "5", date(2026, 1, 15)), 50000, today=TODAY)
    assert p.balance_at_promo_end is None
    assert p.months == 2


def test_promo_paid_off_inside_promo() -> None:
    p = project(50000, terms("12", "0", date(2026, 6, 15)), 50000, today=TODAY)
    assert p.months == 1
    assert p.balance_at_promo_end == 0


def test_promo_with_no_final_apr_is_zero_after() -> None:
    p = project(30000, terms(None, "0", date(2026, 2, 15)), 10000, today=TODAY)
    assert p.months == 3
    assert p.total_interest == 0


def test_nothing_owed() -> None:
    assert project(0, terms("12"), 100, today=TODAY) == debt.Projection(TODAY, 0, None, 0)
    assert project(-5, terms("12"), None, today=TODAY).months == 0
    ahead = project(0, terms("12", "0", date(2026, 6, 1)), 100, today=TODAY)
    assert ahead.balance_at_promo_end == 0


def test_payment_none_is_never() -> None:
    p = project(1000, terms("0"), None, today=TODAY)
    assert p.payoff_on is None
    assert p.months is None


def test_month_ends() -> None:
    assert debt.month_ends(date(2026, 11, 29)) == [
        date(2026, 7, 31),
        date(2026, 8, 31),
        date(2026, 9, 30),
        date(2026, 10, 31),
    ]
    assert debt.month_ends(date(2026, 1, 1), 2) == [date(2025, 11, 30), date(2025, 12, 31)]
    assert debt.month_ends(date(2028, 3, 31), 1) == [date(2028, 2, 29)]


def test_carried() -> None:
    pts = [(date(2026, 3, 1), 300), (date(2026, 1, 1), 100), (date(2026, 2, 1), 200)]
    assert debt.carried(pts, date(2026, 2, 15)) == 200
    assert debt.carried(pts, date(2026, 3, 1)) == 300
    assert debt.carried(pts, date(2025, 12, 31)) is None
    assert debt.carried([], date(2026, 1, 1)) is None


def test_promo_then_never() -> None:
    """Two promo months of 500 leave 99000, then APR interest of 990 beats the payment."""
    p = project(100000, terms("12", "0", date(2026, 3, 15)), 500, today=TODAY)
    assert p == debt.Projection(
        payoff_on=None, months=None, balance_at_promo_end=99000, total_interest=0
    )
