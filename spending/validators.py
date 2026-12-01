"""Field validators shared by the models."""

from django.core.exceptions import ValidationError

from spending.money import currency_code


def validate_currency_code(value: object) -> None:
    """Refuses anything `currency_code` refuses, so the admin shows why next to the field.

    The database only checks for three upper-case letters. The API needs the code's ISO
    4217 minor unit to send an amount, so a code without one (XAU, a typo) would save and
    then break every list that shows the row.
    """
    try:
        currency_code(value)
    except (ValueError, TypeError) as error:
        raise ValidationError(str(error), code="currency") from error
