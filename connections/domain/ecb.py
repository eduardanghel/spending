"""One ECB reference quote. Pure data, so domain code can use it without a network client."""

from dataclasses import dataclass
from datetime import date
from decimal import Decimal


@dataclass(frozen=True, slots=True)
class EcbQuote:
    date: date
    quote: str
    rate: Decimal  # EUR -> quote
