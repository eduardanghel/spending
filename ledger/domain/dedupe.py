"""The one upsert key for transactions. Pure Python: no Django imports."""

import hashlib
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import replace
from datetime import date

from connections.domain.banksync import NormalisedTransaction
from connections.domain.statements import normalise_description

# A stored row as `keyed_by_reference` compares it: date, amount, currency, description.
type Booking = tuple[date, int, str, str]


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


def _key(row: NormalisedTransaction, external_id: str | None) -> str:
    return dedupe_hash(
        external_id=external_id,
        booked_on=row.booked_on,
        amount=row.amount,
        currency=row.currency,
        description=row.description,
        occurrence=row.occurrence,
    )


def reference_keys(rows: Iterable[NormalisedTransaction]) -> set[str]:
    """Both keys each row with a `reference` could take: by reference and by occurrence.
    The stored rows under them are what `keyed_by_reference` needs."""
    return {
        key for row in rows if row.reference for key in (_key(row, row.reference), _key(row, None))
    }


def keyed_by_reference(
    rows: Sequence[NormalisedTransaction], stored: Mapping[str, Booking]
) -> list[NormalisedTransaction]:
    """Give each row with a `reference` the key it already has on the account, if any.

    A file keys a row by its bank reference only when no other row of the file shares it,
    so the same booking can arrive keyed by reference from one file and by occurrence from
    another. `stored` maps keys already on the account to their bookings.

    A row whose reference repeats in its file takes the stored reference key if the row
    there has its date, amount and currency (a matching description first, as the bank
    may reword one), and no other row took it. Otherwise it keeps its occurrence key.

    A row whose reference is unique in its file keeps its occurrence key only if that is
    stored and the reference key doesn't hold this booking. Otherwise it takes the
    reference key, even over a stored row that differs: that is the same booking
    corrected, say by a parser fix re-normalised from the stored file.
    """
    taken: set[str] = set()  # stored reference keys a row has taken
    chosen: set[int] = set()  # the indexes of those rows
    for exact in (True, False):
        for index, row in enumerate(rows):
            by_reference = _key(row, row.reference) if row.reference else ""
            booking = stored.get(by_reference)
            if booking is None or by_reference in taken or index in chosen:
                continue
            if booking[:3] == (row.booked_on, row.amount, row.currency) and (
                not exact or booking[3] == normalise_description(row.description)
            ):
                taken.add(by_reference)
                chosen.add(index)
    keyed = []
    for index, row in enumerate(rows):
        if not row.reference:
            keyed.append(row)
            continue
        if index in chosen:
            external_id: str | None = row.reference
        elif row.external_id and _key(row, None) not in stored:
            # Unique in its file, so no other row can hold its reference key.
            external_id = row.reference
        else:
            external_id = None
        keyed.append(replace(row, external_id=external_id))
    return keyed
