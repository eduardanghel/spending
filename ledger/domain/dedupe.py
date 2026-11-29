"""The one upsert key for transactions. Pure Python: no Django imports."""

import hashlib
from datetime import date

from connections.domain.statements import normalise_description


def dedupe_hash(
    *,
    external_id: str | None,
    booked_on: date,
    amount: int,
    currency: str,
    description: str,
    occurrence: int = 0,
) -> str:
    """Return the 64-hex `dedupe_hash` for a transaction.

    With a provider id the hash depends on the id alone. Without one it
    depends on the content, plus `occurrence`: the row's 0-based position
    among rows with the same date, amount, currency and normalised
    description in one fetch or file, in the provider's order. That keeps two
    identical coffees on the same day as two rows.
    """
    if occurrence < 0:
        raise ValueError("occurrence must be >= 0")
    if external_id:
        key = "id:" + external_id
    else:
        norm = normalise_description(description)
        key = f"content:{booked_on.isoformat()}|{amount}|{currency}|{norm}|{occurrence}"
    return hashlib.sha256(key.encode()).hexdigest()
