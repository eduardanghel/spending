"""Sanity rules for transfer pairs and refund links. Pure Python: no Django imports."""

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class Leg:
    """One side of a link: the account it sits on and its signed minor-unit amount."""

    account_id: int
    amount: int


def transfer_pair_errors(out_leg: Leg, in_leg: Leg) -> list[str]:
    """Return why these two legs can't be a transfer; empty means they can."""
    errors = []
    if out_leg.account_id == in_leg.account_id:
        errors.append("A transfer's two legs must be on different accounts.")
    if out_leg.amount >= 0:
        errors.append("The outgoing leg of a transfer must be negative.")
    if in_leg.amount <= 0:
        errors.append("The incoming leg of a transfer must be positive.")
    return errors


def refund_link_errors(refund: Leg, original: Leg) -> list[str]:
    """Return why this can't be a refund of that purchase; empty means it can."""
    errors = []
    if refund.amount <= 0:
        errors.append("A refund must be a credit (positive amount).")
    if original.amount >= 0:
        errors.append("The original purchase of a refund must be a debit (negative amount).")
    return errors
