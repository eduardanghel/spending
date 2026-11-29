"""Pure FX rules: turn ECB quotes into reporting-currency rates, and pick one for a day.

No Django here. A rate means one major unit of a currency buys that many units of the
reporting currency.
"""

from collections.abc import Mapping, Sequence
from datetime import date, timedelta
from decimal import ROUND_HALF_EVEN, Decimal, localcontext

from connections.domain.ecb import EcbQuote
from spending.money import FX_RATE_DECIMALS

_PRECISION = 50
_QUANTUM = Decimal(1).scaleb(-FX_RATE_DECIMALS)
_EUR = "EUR"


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
