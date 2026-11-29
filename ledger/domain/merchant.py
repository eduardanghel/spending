"""The merchant name, as the provider sent it. Pure Python: no Django imports.

The connector's parser already picked the provider's merchant field, else its
description (architecture section 4a). This only collapses whitespace and fits the
column; renaming a merchant is Eddie's rules, which are data (M4).
"""

MAX_LENGTH = 255  # Transaction.merchant


def merchant_name(merchant_raw: str) -> str:
    """`merchant_raw` with runs of whitespace collapsed to one space, cut to the column."""
    return " ".join(merchant_raw.split())[:MAX_LENGTH]
