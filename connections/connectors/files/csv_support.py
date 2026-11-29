"""Cell parsing shared by the CSV importers. Provider-neutral: no format names here."""

from datetime import date, datetime

from connections.domain.statements import parse_amount
from spending.money import currency_code


class Bad(Exception):
    """One row can't be read. Carries the `Rejected` reason."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


def parse_date(text: str, fmt: str) -> date:
    try:
        return datetime.strptime(text.strip(), fmt).date()
    except ValueError:
        raise Bad("bad_row") from None


def parse_money(text: str, currency: str) -> int:
    try:
        return parse_amount(text, currency)
    except ValueError as error:
        raise Bad("bad_precision" if "decimal places" in str(error) else "bad_row") from None


def parse_code(text: str) -> str:
    """An ISO 4217 code, read case-insensitively and returned upper-case."""
    try:
        return currency_code(text.strip().upper())
    except ValueError:
        raise Bad("bad_currency") from None
