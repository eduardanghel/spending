"""Decide a transaction's flow kind. Pure Python: no Django imports.

The kind comes from the sign, the account type, whether the row is half of a transfer
pair or linked to the purchase it refunds, a rule of Eddie's, and the provider's
structured hint. A descriptor's words never decide a kind: the one thing looked for in it
is the name of one of Eddie's investing institutions, which the caller passes in as data
(spec S4.7, correction #101).
"""

import re
from dataclasses import dataclass

from ledger.domain.accounts import AccountType

# FlowKind and Transaction.ReviewReason values; a test checks they stay valid.
SPEND, INCOME, TRANSFER = "spend", "income", "transfer"
SAVING_INVESTING, REFUND, FEE = "saving_investing", "refund", "fee"
INTEREST, DEBT_REPAYMENT = "interest", "debt_repayment"
TRANSFER_UNMATCHED, TRANSFER_AMBIGUOUS = "transfer_unmatched", "transfer_ambiguous"

_DEBT_ACCOUNTS: frozenset[AccountType] = frozenset({"card", "loan"})
_INVESTING_ACCOUNTS: frozenset[AccountType] = frozenset({"savings", "broker", "pension"})


@dataclass(frozen=True, slots=True)
class FlowInput:
    amount: int
    account_type: AccountType
    descriptor: str  # read only to find an investing institution's name (data, never code)
    hint: str  # "" or a FlowHint value, from the provider's structured fields
    pair_in_account_type: AccountType | None  # set when this row is in a pair
    current_reason: str  # so transfer_ambiguous is respected
    rule_kind: str = ""  # the flow kind one of Eddie's rules sets, "" when none does
    is_refund: bool = False  # the row is linked to the purchase it reverses


def _words(text: str) -> str:
    return " ".join(text.casefold().split())


def names_institution(descriptor: str, name: str) -> bool:
    """True when `name` appears in `descriptor` as whole words, ignoring case and spacing."""
    wanted = _words(name)
    if not wanted:
        return False
    pattern = rf"(?<![^\W_]){re.escape(wanted)}(?![^\W_])"
    return re.search(pattern, _words(descriptor)) is not None


def classify(row: FlowInput, investing_names: frozenset[str]) -> tuple[str, str]:
    """Return (FlowKind value, the review_reason this stage owns, or "").

    A row already flagged `transfer_ambiguous` gets its kind but no reason of ours, so the
    stage leaves the matcher's reason alone.
    """
    kind, reason = _kind(row, investing_names)
    if row.current_reason == TRANSFER_AMBIGUOUS:
        reason = ""
    return kind, reason


def _by_sign(amount: int) -> str:
    return INCOME if amount > 0 else SPEND


def _kind(row: FlowInput, investing_names: frozenset[str]) -> tuple[str, str]:
    paired = row.pair_in_account_type
    if paired is not None:
        if paired in _DEBT_ACCOUNTS:
            return DEBT_REPAYMENT, ""
        if paired in _INVESTING_ACCOUNTS:
            return SAVING_INVESTING, ""
        return TRANSFER, ""
    if row.is_refund:
        return REFUND, ""
    if row.rule_kind:
        return row.rule_kind, ""
    if row.hint == INTEREST:
        return INTEREST, ""
    if row.hint == FEE:
        return FEE, ""
    if row.amount < 0 and any(names_institution(row.descriptor, n) for n in investing_names):
        return SAVING_INVESTING, ""
    if row.amount > 0 and row.account_type in _DEBT_ACCOUNTS:
        if row.hint == REFUND:
            return REFUND, ""
        return DEBT_REPAYMENT, TRANSFER_UNMATCHED
    if row.hint == TRANSFER:
        return _by_sign(row.amount), TRANSFER_UNMATCHED
    return _by_sign(row.amount), ""
