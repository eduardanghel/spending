"""The learned-rule state machine (spec S4.4): when a choice strengthens or switches a rule."""

from ledger.domain.learning import LearnedState, learn

A, B, C = 1, 2, 3


def test_learn_first_confirmation_creates() -> None:
    assert learn(None, A) == LearnedState(category_id=A, confirmations=1, pending_category_id=None)


def test_learn_same_category_strengthens() -> None:
    state = learn(learn(None, A), A)
    assert state == LearnedState(A, 2, None)
    assert learn(state, A) == LearnedState(A, 3, None)


def test_learn_same_category_clears_pending() -> None:
    assert learn(LearnedState(A, 4, B), A) == LearnedState(A, 5, None)


def test_learn_switches_on_second_in_a_row() -> None:
    strong = LearnedState(A, 7, None)
    once = learn(strong, B)
    # One different choice only marks it pending: the rule still says A, at full strength.
    assert once == LearnedState(A, 7, B)
    # The second in a row switches, and the new category starts from one confirmation.
    assert learn(once, B) == LearnedState(B, 1, None)


def test_learn_interrupted_switch_resets() -> None:
    state = learn(None, A)
    state = learn(state, B)
    state = learn(state, A)
    assert state == LearnedState(A, 2, None)
    # B is no longer one away from switching: it has to start over.
    assert learn(state, B) == LearnedState(A, 2, B)


def test_learn_different_pending_replaces_pending() -> None:
    # A then B then C: C isn't B's second, so it becomes the new pending and nothing switches.
    assert learn(LearnedState(A, 3, B), C) == LearnedState(A, 3, C)
    assert learn(learn(LearnedState(A, 3, B), C), C) == LearnedState(C, 1, None)
