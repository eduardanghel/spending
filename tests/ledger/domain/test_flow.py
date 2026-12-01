from typing import Any

import pytest

from ledger.domain.flow import FlowInput, classify, names_institution
from ledger.models import FlowKind, Transaction

NAMES = frozenset({"synthvest", "north pension co"})


def row(amount: int = -1000, account_type: str = "current", **over: Any) -> FlowInput:
    fields: dict[str, Any] = {
        "amount": amount,
        "account_type": account_type,
        "descriptor": "SYNTH SHOP",
        "hint": "",
        "pair_in_account_type": None,
        "current_reason": "",
    }
    fields.update(over)
    return FlowInput(**fields)


CASES: list[tuple[str, FlowInput, frozenset[str], tuple[str, str]]] = [
    # Rule 1: paired
    (
        "pair_into_savings",
        row(500, "savings", pair_in_account_type="savings"),
        NAMES,
        ("saving_investing", ""),
    ),
    (
        "pair_out_to_savings",
        row(-500, pair_in_account_type="savings"),
        NAMES,
        ("saving_investing", ""),
    ),
    ("pair_into_broker", row(-500, pair_in_account_type="broker"), NAMES, ("saving_investing", "")),
    (
        "pair_into_pension",
        row(-500, pair_in_account_type="pension"),
        NAMES,
        ("saving_investing", ""),
    ),
    (
        "pair_into_card",
        row(500, "card", pair_in_account_type="card"),
        NAMES,
        ("debt_repayment", ""),
    ),
    ("pair_into_loan", row(-500, pair_in_account_type="loan"), NAMES, ("debt_repayment", "")),
    ("pair_current_to_current", row(-500, pair_in_account_type="current"), NAMES, ("transfer", "")),
    (
        "pair_beats_fee_hint",
        row(-500, hint="fee", pair_in_account_type="current"),
        NAMES,
        ("transfer", ""),
    ),
    # Rule 2: hints
    ("fee_hint_outflow", row(-300, hint="fee"), NAMES, ("fee", "")),
    ("interest_hint_negative", row(-300, "loan", hint="interest"), NAMES, ("interest", "")),
    ("interest_hint_positive", row(300, "savings", hint="interest"), NAMES, ("interest", "")),
    (
        "fee_descriptor_without_hint_is_spend",
        row(-300, descriptor="MONTHLY ACCOUNT FEE"),
        NAMES,
        ("spend", ""),
    ),
    (
        "interest_descriptor_without_hint_is_spend",
        row(-300, descriptor="INTEREST CHARGED"),
        NAMES,
        ("spend", ""),
    ),
    (
        "transfer_descriptor_without_hint_is_spend",
        row(-300, descriptor="TRANSFER"),
        NAMES,
        ("spend", ""),
    ),
    (
        "outflow_names_investing_institution",
        row(-300, descriptor="DD SynthVest ISA"),
        NAMES,
        ("saving_investing", ""),
    ),
    # Unpaired, out of a savings, broker or pension account to an investing institution:
    # a move between two wealth accounts, not spend (issue #342).
    (
        "savings_outflow_names_investing_institution",
        row(-300, "savings", descriptor="TRANSFER TO SYNTHVEST ISA"),
        NAMES,
        ("saving_investing", ""),
    ),
    (
        "broker_outflow_names_investing_institution",
        row(-300, "broker", descriptor="North Pension Co contribution"),
        NAMES,
        ("saving_investing", ""),
    ),
    (
        "pension_outflow_names_investing_institution_with_transfer_hint",
        row(-300, "pension", descriptor="SYNTHVEST", hint="transfer"),
        NAMES,
        ("saving_investing", ""),
    ),
    ("investing_name_any_case", row(-300, descriptor="synthvest"), NAMES, ("saving_investing", "")),
    (
        "investing_name_multi_word_spaced",
        row(-300, descriptor="NORTH   PENSION  CO ref 1"),
        NAMES,
        ("saving_investing", ""),
    ),
    (
        "investing_name_inside_longer_word",
        row(-300, descriptor="SYNTHVESTMENTS LTD"),
        NAMES,
        ("spend", ""),
    ),
    ("investing_name_after_letters", row(-300, descriptor="ANTISYNTHVEST"), NAMES, ("spend", "")),
    ("investing_name_next_to_digit", row(-300, descriptor="SYNTHVEST2"), NAMES, ("spend", "")),
    (
        "inflow_names_investing_institution",
        row(300, descriptor="SYNTHVEST PAYOUT"),
        NAMES,
        ("income", ""),
    ),
    (
        "outflow_with_no_investing_names",
        row(-300, descriptor="SYNTHVEST"),
        frozenset(),
        ("spend", ""),
    ),
    ("empty_name_never_matches", row(-300, descriptor="ANYTHING"), frozenset({""}), ("spend", "")),
    # Rule 3: unpaired credit on a card or loan
    ("card_credit_no_hint", row(500, "card"), NAMES, ("debt_repayment", "transfer_unmatched")),
    (
        "card_credit_repayment_hint",
        row(500, "card", hint="repayment"),
        NAMES,
        ("debt_repayment", "transfer_unmatched"),
    ),
    ("loan_credit_no_hint", row(500, "loan"), NAMES, ("debt_repayment", "transfer_unmatched")),
    ("card_credit_refund_hint", row(500, "card", hint="refund"), NAMES, ("refund", "")),
    ("card_debit_is_spend", row(-500, "card"), NAMES, ("spend", "")),
    # Rule 4: unpaired transfer hint
    ("transfer_hint_outflow", row(-500, hint="transfer"), NAMES, ("spend", "transfer_unmatched")),
    ("transfer_hint_inflow", row(500, hint="transfer"), NAMES, ("income", "transfer_unmatched")),
    # Rule 5: by sign
    ("plain_outflow", row(-500), NAMES, ("spend", "")),
    ("plain_inflow", row(500), NAMES, ("income", "")),
    ("zero_amount_is_spend", row(0), NAMES, ("spend", "")),
    ("refund_hint_on_current_is_income", row(500, hint="refund"), NAMES, ("income", "")),
]


@pytest.mark.parametrize(("case", "item", "names", "want"), CASES, ids=[c[0] for c in CASES])
def test_classify(case: str, item: FlowInput, names: frozenset[str], want: tuple[str, str]) -> None:
    assert classify(item, names) == want


@pytest.mark.parametrize(("case", "item", "names", "want"), CASES, ids=[c[0] for c in CASES])
def test_ambiguous_row_keeps_no_reason_of_its_own(
    case: str, item: FlowInput, names: frozenset[str], want: tuple[str, str]
) -> None:
    ambiguous = FlowInput(
        item.amount,
        item.account_type,
        item.descriptor,
        item.hint,
        item.pair_in_account_type,
        "transfer_ambiguous",
    )
    assert classify(ambiguous, names) == (want[0], "")


def test_rule_kind_beats_hint_but_not_pair() -> None:
    hinted = row(-500, hint="fee", descriptor="SYNTHVEST top up", rule_kind="saving_investing")
    assert classify(hinted, NAMES) == ("saving_investing", "")
    debt = row(500, "card", rule_kind="transfer")
    assert classify(debt, NAMES) == ("transfer", "")
    paired = row(-500, pair_in_account_type="broker", rule_kind="transfer")
    assert classify(paired, NAMES) == ("saving_investing", "")


def test_rule_kind_clears_transfer_unmatched() -> None:
    plain = row(-500, hint="transfer")
    assert classify(plain, NAMES) == ("spend", "transfer_unmatched")
    ruled = row(-500, hint="transfer", rule_kind="saving_investing")
    assert classify(ruled, NAMES) == ("saving_investing", "")


def test_returned_strings_are_valid_model_values() -> None:
    kinds = {c[3][0] for c in CASES}
    reasons = {c[3][1] for c in CASES} - {""}
    assert kinds <= set(FlowKind.values)
    assert reasons <= set(Transaction.ReviewReason.values)
    assert len(kinds) == len(FlowKind.values)  # every kind is reachable


@pytest.mark.parametrize(
    ("descriptor", "name", "want"),
    [
        ("Pay SYNTHVEST now", "synthvest", True),
        ("SYNTHVEST", "SynthVest", True),
        ("synthvest-isa", "synthvest", True),
        ("a  north   pension co b", "North Pension Co", True),
        ("SYNTHVESTMENTS", "synthvest", False),
        ("XSYNTHVEST", "synthvest", False),
        ("SYNTHVEST1", "synthvest", False),
        ("anything", "", False),
        ("anything", "   ", False),
        ("a.b (c)", "a.b", True),
    ],
)
def test_names_institution(descriptor: str, name: str, want: bool) -> None:
    assert names_institution(descriptor, name) is want


def test_refund_link_makes_a_refund_after_the_pair_check() -> None:
    card_credit = row(500, "card", is_refund=True)
    assert classify(card_credit, NAMES) == ("refund", "")
    ruled = row(500, rule_kind="income", hint="transfer", is_refund=True)
    assert classify(ruled, NAMES) == ("refund", "")
    paired = row(500, "card", pair_in_account_type="card", is_refund=True)
    assert classify(paired, NAMES) == ("debt_repayment", "")
