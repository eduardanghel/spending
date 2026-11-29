"""What a provider's own structured fields say about a transaction's flow.

Provider-neutral: any connector maps into these. A hint comes only from a field the
provider documents, never from words in a description.
"""

from enum import StrEnum


class FlowHint(StrEnum):
    INTEREST = "interest"
    FEE = "fee"
    REPAYMENT = "repayment"
    TRANSFER = "transfer"
    REFUND = "refund"
