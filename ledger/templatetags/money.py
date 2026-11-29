"""Template filter that shows minor units as a major-unit amount, with no float."""

from django import template

from spending.money import minor_exponent

register = template.Library()

EMPTY = "—"


@register.filter
def minor_to_major(minor: int | None, currency: str) -> str:
    """`30238|minor_to_major:"GBP"` gives `302.38`; JPY 1500 gives `1,500`."""
    if minor is None:
        return EMPTY
    exponent = minor_exponent(currency)
    whole, fraction = divmod(abs(minor), 10**exponent)
    text = f"{whole:,}"
    if exponent:
        text += f".{fraction:0{exponent}d}"
    return f"-{text}" if minor < 0 else text
