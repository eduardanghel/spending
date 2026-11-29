from datetime import date

import pytest

from connections.domain.statements import (
    Direction,
    StatementError,
    StatementRow,
    card_original,
    check_running_balances,
    check_running_total,
    check_sum,
    debit_credit_amount,
    debit_credit_direction,
    mt940_direction,
    occurrences,
    parse_amount,
    parse_symbol_amount,
    signed_amount,
    statement_account_id,
)
from ledger.domain.dedupe import dedupe_hash
from spending.errors import SafeError

IBAN = "CH9300762011623852957"


def row(description: str = "Coffee", *, amount: int = -450, day: int = 1) -> StatementRow:
    return StatementRow(
        booked_on=date(2026, 10, day),
        value_on=None,
        amount=amount,
        currency="CHF",
        description=description,
        merchant_raw=description,
        external_id=None,
    )


def test_account_id_is_hashed_stable_and_family_scoped() -> None:
    key = statement_account_id("mt940", IBAN)
    assert key.startswith("f-")
    assert len(key) == 34
    assert IBAN not in key
    assert key == statement_account_id("mt940", IBAN)
    assert key != statement_account_id("alpian_pdf", IBAN)
    assert key != statement_account_id("mt940", "CH5604835012345678009")


def test_occurrences_count_identical_rows_in_order() -> None:
    a, b = row("Coffee"), row("Tea")
    assert occurrences([a, b, a, a]) == [0, 0, 1, 2]


def test_occurrences_ignore_case_and_spacing_in_descriptions() -> None:
    assert occurrences([row("Coffee  Shop"), row("coffee shop"), row(" COFFEE SHOP ")]) == [0, 1, 2]


def test_occurrences_separate_by_date_and_amount() -> None:
    assert occurrences([row(day=1), row(day=2), row(amount=-500), row()]) == [0, 0, 0, 1]


def test_occurrences_agree_with_dedupe_hash() -> None:
    def key(r: StatementRow, n: int) -> str:
        return dedupe_hash(
            external_id=None,
            booked_on=r.booked_on,
            amount=r.amount,
            currency=r.currency,
            description=r.description,
            occurrence=n,
        )

    # Rows occurrences calls identical hash alike at the same occurrence, and differ otherwise.
    first, second = row("Coffee  Shop"), row("COFFEE shop")
    assert key(first, 0) == key(second, 0)
    assert key(first, 0) != key(second, 1)
    assert occurrences([first, second]) == [0, 1]
    assert key(row("Coffee"), 0) != key(row("Tea"), 0)


def test_running_total() -> None:
    assert check_running_total(100000, [250000, -4550], 345450)
    assert not check_running_total(100000, [250000, -4550], 345451)
    assert not check_running_total(100000, [250000, -4550], 345449)
    assert check_running_total(5, [], 5)


@pytest.mark.parametrize(
    ("text", "currency", "decimal", "expected"),
    [
        ("1'234.50", "CHF", ".", 123450),
        ("1,234.50", "CHF", ".", 123450),
        ("342,1", "CHF", ",", 34210),
        ("5", "JPY", ".", 5),
        ("$1,234.56", "USD", ".", 123456),
        ("£12.30", "GBP", ".", 1230),
        ("€ 7", "EUR", ".", 700),
        (" -12.5 ", "CHF", ".", -1250),
        ("-$1,000.00", "USD", ".", -100000),
        ("+3.00", "CHF", ".", 300),
        ("1 234,56", "CHF", ",", 123456),
        ("1'234'567.00", "CHF", ".", 123456700),
        ("12 345", "CHF", ".", 1234500),
        ("1,234,567", "JPY", ".", 1234567),
    ],
)
def test_parse_amount(text: str, currency: str, decimal: str, expected: int) -> None:
    assert parse_amount(text, currency, decimal=decimal) == expected


@pytest.mark.parametrize(
    ("text", "currency", "decimal"),
    [
        ("1.005", "GBP", "."),
        ("1E3", "GBP", "."),
        ("1e3", "GBP", "."),
        ("", "GBP", "."),
        ("  ", "GBP", "."),
        ("$", "USD", "."),
        ("1.2.3", "GBP", "."),
        ("1,2,3", "GBP", ","),
        ("1.005", "GBP", ","),
        ("5.5", "JPY", "."),
        ("NaN", "GBP", "."),
        ("--5", "GBP", "."),
        ("1.", "GBP", "."),
        ("١٢", "GBP", "."),
    ],
)
def test_parse_amount_refuses(text: str, currency: str, decimal: str) -> None:
    with pytest.raises(ValueError):
        parse_amount(text, currency, decimal=decimal)


@pytest.mark.parametrize("text", ["$5.00", "£5.00", "€ 5.00", "-$5.00", "+€5", "5.00$", "CHF 5"])
def test_parse_amount_without_symbols_refuses_any(text: str) -> None:
    with pytest.raises(ValueError):
        parse_amount(text, "CHF", symbols=False)


def test_parse_amount_without_symbols_still_reads_plain_amounts() -> None:
    assert parse_amount("1'234.50", "CHF", symbols=False) == 123450
    assert parse_amount("-0.01", "CHF", symbols=False) == -1


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("$1,234.56", 123456),
        ("-$1,234.56", -123456),
        ("- $0.01", -1),
        ("+$5", 500),
        ("$0.00", 0),
    ],
)
def test_parse_symbol_amount(text: str, expected: int) -> None:
    assert parse_symbol_amount(text, "$", "USD") == expected


@pytest.mark.parametrize(
    "text",
    [
        "1,234.56",
        "-1.00",
        "£5.00",
        "-£5.00",
        "€5.00",
        "$-5.00",
        "$+5",
        "$$5",
        "-$",
        "$",
        "",
        "US$5",
    ],
)
def test_parse_symbol_amount_refuses_another_symbol_or_none(text: str) -> None:
    with pytest.raises(ValueError):
        parse_symbol_amount(text, "$", "USD")


def test_debit_credit_amount_is_credit_less_debit() -> None:
    assert debit_credit_amount(0, 5000) == 5000
    assert debit_credit_amount(3000, 0) == -3000
    assert debit_credit_amount(1, 0) == -1
    assert debit_credit_amount(0, 0) == 0
    assert debit_credit_amount(1000, 6000) == 5000


@pytest.mark.parametrize(("debit", "credit"), [(-1, 0), (0, -1), (-3000, 5000)])
def test_debit_credit_amount_refuses_a_signed_cell(debit: int, credit: int) -> None:
    # A minus sign inside a Debit or Credit column would flip the row's direction.
    with pytest.raises(ValueError):
        debit_credit_amount(debit, credit)


def test_debit_credit_direction() -> None:
    assert debit_credit_direction(0, 1) is Direction.CREDIT
    assert debit_credit_direction(1, 0) is Direction.DEBIT
    assert debit_credit_direction(0, 0) is None
    assert debit_credit_direction(1, 1) is None
    with pytest.raises(ValueError):
        debit_credit_direction(-1, 0)


def test_running_balances_follow_each_row() -> None:
    assert check_running_balances(10000, [5000, -3000], [15000, 12000])
    assert check_running_balances(10000, [], [])
    # Negative balances, crossing zero both ways.
    assert check_running_balances(-500, [-1000, 2500, -1000], [-1500, 1000, 0])


@pytest.mark.parametrize(
    ("opening", "amounts", "balances"),
    [
        (10000, [5000, -3000], [15001, 12000]),  # one minor unit off, then back on track
        (10000, [5000, -3000], [15000, 11999]),  # the last one off by one
        (10000, [5000, -3000], [5000, 2000]),  # the first amount's sign flipped
        (10000, [-5000, 3000], [15000, 12000]),  # both signs flipped
        (-500, [-1000], [500]),  # a negative opening read as positive
        (-500, [-1000], [-500]),  # the amount dropped
        (10000, [5000], []),  # a balance missing
        (10000, [], [10000]),  # a balance with no row
    ],
)
def test_running_balances_that_do_not_follow(
    opening: int, amounts: list[int], balances: list[int]
) -> None:
    assert not check_running_balances(opening, amounts, balances)


def test_sum_of_parts() -> None:
    assert check_sum([20000, 3456, 100000], 123456)
    assert check_sum([-20000, 3456, 100000], 83456)  # a negative part, a margin debit
    assert check_sum([], 0)
    assert check_sum([-5, 5], 0)
    assert not check_sum([20000, 3456, 100000], 123457)
    assert not check_sum([20000, 3456, 100000], 123455)
    assert not check_sum([-20000, 3456, 100000], 123456)  # the sign dropped
    assert not check_sum([], 1)


def test_statement_error_is_safe_and_shows_its_code() -> None:
    err = StatementError("balance_mismatch")
    assert isinstance(err, SafeError)
    assert err.code == "balance_mismatch"
    assert str(err) == "balance_mismatch"


@pytest.mark.parametrize(
    ("amount", "magnitude", "currency", "row_currency", "expected"),
    [
        (-2000, 1800, "GBP", "CHF", (-1800, "GBP")),
        (2000, 1800, "GBP", "CHF", (1800, "GBP")),
        (0, 1800, "GBP", "CHF", (None, "")),
        (-2000, 0, "GBP", "CHF", (None, "")),
        (0, 0, "GBP", "CHF", (None, "")),
        (-2000, 1800, "CHF", "CHF", (None, "")),
        (-2000, 1800, "", "CHF", (None, "")),
    ],
)
def test_card_original_follows_the_rows_sign_and_skips_zeros(
    amount: int, magnitude: int, currency: str, row_currency: str, expected: tuple[int | None, str]
) -> None:
    assert card_original(amount, magnitude, currency, row_currency) == expected


def test_signed_amount_puts_money_out_below_zero() -> None:
    assert signed_amount(4550, Direction.DEBIT) == -4550
    assert signed_amount(4550, Direction.CREDIT) == 4550
    assert signed_amount(0, Direction.DEBIT) == 0


def test_signed_amount_refuses_a_signed_magnitude() -> None:
    # A minus sign on a magnitude would flip a debit into a credit, so it is refused.
    with pytest.raises(ValueError):
        signed_amount(-4550, Direction.CREDIT)


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        ("C", Direction.CREDIT),
        ("D", Direction.DEBIT),
        ("RD", Direction.CREDIT),  # a reversed debit puts money back
        ("RC", Direction.DEBIT),  # a reversed credit takes it out again
    ],
)
def test_mt940_direction(status: str, expected: Direction) -> None:
    assert mt940_direction(status) is expected


@pytest.mark.parametrize("status", ["", "c", "CR", "DR", "R", None, 1])
def test_mt940_direction_refuses_anything_else(status: object) -> None:
    with pytest.raises(ValueError):
        mt940_direction(status)
