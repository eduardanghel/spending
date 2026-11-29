"""A transaction's country, from the provider's own location field. Pure Python.

Country codes and names come from `pycountry`'s copy of ISO 3166, never from a table of
ours (architecture section 4a). A value the provider doesn't send, or one ISO 3166
doesn't know, gives a blank country: it is shown as nothing rather than guessed.
"""

import pycountry


def country_code(value: str | None) -> str:
    """The ISO 3166-1 alpha-2 code for a country code (alpha-2, alpha-3, numeric) or name.

    "" for None, blank, or anything `pycountry` can't look up.
    """
    text = (value or "").strip()
    if not text:
        return ""
    try:
        country = pycountry.countries.lookup(text)
    except LookupError:
        return ""
    return str(country.alpha_2)
