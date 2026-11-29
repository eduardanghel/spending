"""Link a credit to the purchase it reverses (spec S4.5). Pure Python: no Django imports.

A refund links only to a purchase on the same account, in the same currency, with the
same merchant after case and space folding, booked 0-120 days before it, and with room
left for the whole refund. The newest such purchase wins, then the higher id. Refunds are
taken oldest first, so partial refunds fill one purchase in order. Nothing is guessed:
no fuzzy merchants and no splitting a refund across purchases.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date

from ledger.domain.rules import fold

WINDOW_DAYS = 120


@dataclass(frozen=True, slots=True)
class RefundCandidate:
    id: int
    account_id: int
    booked_on: date
    amount: int  # positive minor units
    currency: str
    merchant: str


@dataclass(frozen=True, slots=True)
class Purchase:
    id: int
    account_id: int
    booked_on: date
    amount: int  # negative minor units
    currency: str
    merchant: str
    already_refunded: int  # minor units of refunds linked to it that this call doesn't decide


def link_refunds(
    candidates: Sequence[RefundCandidate], purchases: Sequence[Purchase]
) -> dict[int, int]:
    """Return refund id -> purchase id for every refund that finds a purchase it fits."""
    room = {p.id: -p.amount - p.already_refunded for p in purchases}
    by_key: dict[tuple[int, str, str], list[Purchase]] = {}
    for p in purchases:
        merchant = fold(p.merchant)
        if p.amount < 0 and merchant:
            by_key.setdefault((p.account_id, p.currency, merchant), []).append(p)
    for group in by_key.values():
        group.sort(key=lambda p: (p.booked_on, p.id), reverse=True)  # newest, then higher id

    links: dict[int, int] = {}
    for refund in sorted(candidates, key=lambda r: (r.booked_on, r.id)):
        merchant = fold(refund.merchant)
        if refund.amount <= 0 or not merchant:
            continue
        for p in by_key.get((refund.account_id, refund.currency, merchant), ()):
            age = (refund.booked_on - p.booked_on).days
            if 0 <= age <= WINDOW_DAYS and room[p.id] >= refund.amount:
                room[p.id] -= refund.amount
                links[refund.id] = p.id
                break
    return links
