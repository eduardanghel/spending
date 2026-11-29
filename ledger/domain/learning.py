"""How Eddie's manual category choices build a learned rule (spec S4.4). Pure Python.

One choice is not enough to overturn a rule that earlier choices built: a different
category first waits as `pending`, and the rule switches only when the next choice for the
same merchant agrees with it.
"""

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class LearnedState:
    """What a learned rule for one merchant says, and how sure it is."""

    category_id: int
    confirmations: int
    pending_category_id: int | None


def learn(state: LearnedState | None, chosen: int) -> LearnedState:
    """The rule's state after Eddie picks `chosen` for one of its merchant's rows."""
    if state is None:
        return LearnedState(chosen, 1, None)
    if chosen == state.category_id:
        return LearnedState(chosen, state.confirmations + 1, None)
    if chosen == state.pending_category_id:
        return LearnedState(chosen, 1, None)
    return LearnedState(state.category_id, state.confirmations, chosen)
