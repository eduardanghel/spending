"""Pure FX rules: turn ECB quotes into reporting-currency rates, and pick one for a day.

No Django here. A rate means one major unit of a currency buys that many units of the
reporting currency.
"""

from collections.abc import Mapping, Sequence
from datetime import date, timedelta
from decimal import ROUND_HALF_EVEN, Decimal, localcontext

from connections.domain.ecb import EcbQuote
from spending.money import FX_RATE_DECIMALS, Money, convert, minor_exponent

_PRECISION = 50
_QUANTUM = Decimal(1).scaleb(-FX_RATE_DECIMALS)
_EUR = "EUR"
# How far back a rate may be dated and still be used for a day.
MAX_AGE_DAYS = 7


def _round(value: Decimal) -> Decimal:
    return value.quantize(_QUANTUM, rounding=ROUND_HALF_EVEN)


def rates_to(quotes: Sequence[EcbQuote], quote_currency: str) -> dict[tuple[date, str], Decimal]:
    """Rates into `quote_currency`, by (day, currency). Days without it are skipped.

    The quote currency itself is left out, and so is EUR when it is the quote currency.
    If the ECB never quotes `quote_currency`, nothing comes back.
    """
    by_day: dict[date, dict[str, Decimal]] = {}
    for q in quotes:
        by_day.setdefault(q.date, {})[q.quote] = q.rate
    out: dict[tuple[date, str], Decimal] = {}
    with localcontext(prec=_PRECISION):
        for day, day_rates in by_day.items():
            if quote_currency == _EUR:
                for code, eur_x in day_rates.items():
                    out[(day, code)] = _round(Decimal(1) / eur_x)
                continue
            eur_q = day_rates.get(quote_currency)
            if eur_q is None:
                continue
            out[(day, _EUR)] = _round(eur_q)
            for code, eur_x in day_rates.items():
                if code != quote_currency:
                    out[(day, code)] = _round(eur_q / eur_x)
    return out


def pick_rate(
    rates: Mapping[date, Decimal],
    booked_on: date,
    *,
    latest_published: date | None,
    max_age_days: int = 7,
) -> Decimal | None:
    """The newest rate dated on or before `booked_on`, at most `max_age_days` older.

    None until the ECB has published for some day on or after `booked_on`.
    """
    if latest_published is None or latest_published < booked_on:
        return None
    oldest = booked_on - timedelta(days=max_age_days)
    dates = [d for d in rates if oldest <= d <= booked_on]
    return rates[max(dates)] if dates else None


def card_amount(
    amount: Money, original: Money | None, reporting: str
) -> tuple[int, Decimal] | None:
    """The card's own amount if in the reporting currency, and the rate it implies.

    The amount is the original's minor units exactly: nothing is multiplied by a rate. The
    implied rate (reporting units per one unit of `amount`'s currency) is for display only.
    None when there is no original, it is in another currency, or either side is zero
    (a zero has no implied rate, and a rate of zero is not a rate).
    """
    if original is None or original.currency != reporting:
        return None
    if amount.minor == 0 or original.minor == 0:
        return None
    with localcontext(prec=_PRECISION):
        shift = minor_exponent(amount.currency) - minor_exponent(original.currency)
        implied = Decimal(original.minor) / Decimal(amount.minor) * Decimal(10) ** shift
        return original.minor, _round(implied)


def to_reporting(
    amount: int | None, currency: str, rates: Mapping[str, Decimal], reporting: str
) -> int | None:
    """`amount` of `currency` in the reporting currency, rounded once, half-even.

    An amount already in the reporting currency comes back as it is. None when there is
    no amount, or no rate for `currency` in `rates` (reporting units per major unit).
    """
    if amount is None:
        return None
    if currency == reporting:
        return amount
    rate = rates.get(currency)
    if rate is None:
        return None
    return convert(Money(amount, currency), rate, reporting).minor
