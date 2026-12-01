import random
from typing import Any

import pytest

from ledger.domain.accounts import ACCOUNT_TYPES, AccountType
from ledger.domain.flow import TRANSFER_UNMATCHED, FlowInput, classify
from ledger.domain.totals import (
    CategoryRow,
    KeyedRow,
    SpendGroup,
    TotalRow,
    Totals,
    spend_by_category,
    spend_by_key,
    totals,
)

GBP = "GBP"


def row(reporting: int | None = -1000, kind: str = "spend", **over: Any) -> TotalRow:
    fields: dict[str, Any] = {
        "amount_reporting": reporting,
        "reporting_currency": GBP,
        "amount": reporting if reporting is not None else -1000,
        "flow_kind": kind,
        "status": "booked",
        "needs_review": False,
        "account_type": "current",
    }
    fields.update(over)
    return TotalRow(**fields)


def run(*rows: TotalRow) -> Totals:
    return totals(rows, currency=GBP)


def test_refund_reduces_spend() -> None:
    t = run(row(-5000), row(1500, "refund"))
    assert (t.spend, t.income) == (3500, 0)
    assert t.currency == GBP


def test_negative_interest_is_spend_positive_is_income() -> None:
    t = run(row(-300, "interest"), row(900, "interest"))
    assert (t.spend, t.income) == (300, 900)


def test_fee_is_spend() -> None:
    assert run(row(-250, "fee")).spend == 250


def test_transfers_never_in_spend() -> None:
    t = run(
        row(-700, "transfer"),
        row(700, "transfer"),
        row(-4000, "debt_repayment"),
        row(-2000, "saving_investing"),
    )
    assert (t.spend, t.income) == (0, 0)
    assert t.moved == {"transfer": 0, "debt_repayment": -4000, "saving_investing": -2000}


def test_moved_always_has_three_keys() -> None:
    assert run().moved == {"transfer": 0, "debt_repayment": 0, "saving_investing": 0}


def test_null_reporting_amount_counted_not_zeroed() -> None:
    t = run(
        row(-1000),
        row(None, amount=-999),
        row(-5000, reporting_currency="EUR"),
    )
    assert (t.spend, t.unconverted) == (1000, 2)


def test_pending_excluded() -> None:
    t = run(row(-1000), row(-9000, status="pending", needs_review=True))
    assert (t.spend, t.pending_excluded, t.needs_review, t.unconverted) == (1000, 1, 0, 0)


def test_review_rows_still_count() -> None:
    t = run(row(-1000, needs_review=True), row(-200))
    assert (t.spend, t.needs_review) == (1200, 1)


def test_unclassified_row_is_in_no_sum() -> None:
    t = run(row(-1000, kind=""))
    assert (t.spend, t.income, t.unconverted) == (0, 0, 0)


def test_total_equals_sum_of_rows() -> None:
    rng = random.Random(20260101)  # noqa: S311 - a fixed-seed test oracle
    kinds = ["spend", "income", "transfer", "saving_investing", "refund", "fee", "interest"]
    kinds += ["debt_repayment"]
    rows = []
    for _ in range(200):
        amount = rng.randint(-50_000, 50_000)
        rows.append(
            row(
                rng.choice([amount, amount, None]),
                rng.choice(kinds),
                amount=amount,
                status=rng.choice(["booked", "booked", "pending"]),
                needs_review=rng.random() < 0.2,
                reporting_currency=rng.choice([GBP, GBP, GBP, "EUR"]),
                account_type=rng.choice(sorted(ACCOUNT_TYPES)),
            )
        )
    t = run(*rows)

    counted = [
        r
        for r in rows
        if r.status == "booked" and r.amount_reporting is not None and r.reporting_currency == GBP
    ]
    spend = -sum(
        r.amount_reporting or 0
        for r in counted
        if r.flow_kind in ("spend", "fee", "refund") or (r.flow_kind == "interest" and r.amount < 0)
    )
    income = sum(
        r.amount_reporting or 0
        for r in counted
        if r.flow_kind == "income" or (r.flow_kind == "interest" and r.amount >= 0)
    )
    moved = {
        k: sum(r.amount_reporting or 0 for r in counted if r.flow_kind == k)
        for k in ("transfer", "debt_repayment", "saving_investing")
    }
    assert (t.spend, t.income, t.moved) == (spend, income, moved)
    wealth = ("savings", "broker", "pension")
    paid_in = sum(
        r.amount_reporting or 0
        for r in counted
        if r.flow_kind == "saving_investing" and r.account_type not in wealth
    )
    taken_out = sum(
        r.amount_reporting or 0
        for r in counted
        if r.flow_kind in ("transfer", "debt_repayment") and r.account_type in wealth
    )
    assert t.saved == -paid_in + taken_out
    assert sum(r.amount_reporting or 0 for r in counted) == income - spend + sum(moved.values())
    assert t.unconverted == sum(
        1
        for r in rows
        if r.status == "booked" and (r.amount_reporting is None or r.reporting_currency != GBP)
    )
    assert t.pending_excluded == sum(1 for r in rows if r.status == "pending")
    assert t.needs_review == sum(1 for r in rows if r.status == "booked" and r.needs_review)


def crow(
    category_id: int | None, reporting: int | None = -1000, kind: str = "spend", **over: Any
) -> CategoryRow:
    base = row(reporting, kind, **over)
    return CategoryRow(
        base.amount_reporting,
        base.reporting_currency,
        base.amount,
        base.flow_kind,
        base.status,
        base.needs_review,
        category_id,
        account_type=base.account_type,
    )


def test_refund_nets_its_category() -> None:
    rows = [crow(1, -5000), crow(1, 1500, "refund"), crow(2, -700)]
    assert spend_by_category(rows, parents={1: None, 2: None}, currency=GBP) == {1: 3500, 2: 700}


def test_child_rolls_up_into_parent() -> None:
    rows = [crow(1, -100), crow(2, -250), crow(3, -50)]
    result = spend_by_category(rows, parents={1: None, 2: 1, 3: 1}, currency=GBP)
    assert result == {1: 400, 2: 250, 3: 50}


def test_unknown_category_is_top_level_and_none_is_uncategorised() -> None:
    rows = [crow(99, -100), crow(None, -40)]
    assert spend_by_category(rows, parents={}, currency=GBP) == {99: 100, None: 40}


def test_pending_unconverted_and_moved_rows_are_ignored() -> None:
    rows = [
        crow(1, -100, status="pending"),
        crow(1, None),
        crow(1, -100, reporting_currency="USD"),
        crow(1, -100, "transfer"),
        crow(1, -100, ""),
    ]
    assert spend_by_category(rows, parents={1: None}, currency=GBP) == {}


def test_top_level_plus_none_equals_spend_total() -> None:
    parents: dict[int, int | None] = {1: None, 2: None, 3: 1, 4: 1, 5: 2}
    kinds = [
        "spend",
        "fee",
        "refund",
        "income",
        "interest",
        "transfer",
        "debt_repayment",
        "saving_investing",
        "",
    ]
    for seed in range(200):
        rng = random.Random(seed)  # noqa: S311 - a fixed-seed test oracle
        rows = []
        for _ in range(rng.randint(0, 40)):
            amount = rng.randint(-20000, 20000)
            rows.append(
                crow(
                    rng.choice([None, 1, 2, 3, 4, 5, 77]),
                    None if rng.random() < 0.1 else amount,
                    rng.choice(kinds),
                    status=rng.choice(["booked", "booked", "pending"]),
                    reporting_currency=rng.choice([GBP, GBP, GBP, "USD"]),
                )
            )
        result = spend_by_category(rows, parents=parents, currency=GBP)
        top = sum(v for k, v in result.items() if k is not None and parents.get(k) is None)
        assert top + result.get(None, 0) == totals(rows, currency=GBP).spend, seed


# --- spend_by_key ---------------------------------------------------------------------------


def krow(key: str, reporting: int | None = -1000, kind: str = "spend", **over: Any) -> KeyedRow:
    fields: dict[str, Any] = {
        "amount_reporting": reporting,
        "reporting_currency": GBP,
        "amount": reporting if reporting is not None else -1000,
        "flow_kind": kind,
        "status": "booked",
        "needs_review": False,
        "account_type": "current",
        "key": key,
        "name": over.pop("name", key),
    }
    fields.update(over)
    return KeyedRow(**fields)


def test_groups_sum_spend_and_count_rows() -> None:
    groups = spend_by_key(
        [krow("a", -500), krow("a", -700), krow("b", -100), krow("a", 200, "refund")],
        currency=GBP,
    )
    assert groups == [SpendGroup("a", "a", 1000, GBP, 3), SpendGroup("b", "b", 100, GBP, 1)]


def test_groups_skip_rows_that_are_not_spend() -> None:
    rows = [
        krow("a", -100, status="pending"),
        krow("a", None),
        krow("a", -100, reporting_currency="USD"),
        krow("a", -100, "transfer"),
        krow("a", 5000, "income"),
        krow("a", -100, ""),
    ]
    assert spend_by_key(rows, currency=GBP) == []


def test_groups_rank_by_spend_then_key() -> None:
    rows = [krow("b", -100), krow("c", -900), krow("a", -100), krow("", -50)]
    assert [g.key for g in spend_by_key(rows, currency=GBP)] == ["c", "a", "b", ""]


def test_a_group_netted_below_zero_still_shows() -> None:
    # A refund this month for last month's purchase: spend is negative, and it must stay in
    # the list so the groups still add up to the month's spend.
    groups = spend_by_key([krow("a", -100), krow("b", 300, "refund")], currency=GBP)
    assert [(g.key, g.spend) for g in groups] == [("a", 100), ("b", -300)]


def test_name_is_the_most_common_spelling_with_ties_alphabetical() -> None:
    rows = [
        krow("shop", name="SHOP"),
        krow("shop", name="Shop"),
        krow("shop", name="Shop"),
        krow("cafe", name="Cafe"),
        krow("cafe", name="CAFE"),
    ]
    names = {g.key: g.name for g in spend_by_key(rows, currency=GBP)}
    assert names == {"shop": "Shop", "cafe": "CAFE"}


def test_name_ignores_rows_that_are_not_spend() -> None:
    rows = [
        krow("a", name="Spend"),
        krow("a", 900, "income", name="Pay"),
        krow("a", 900, "income", name="Pay"),
    ]
    assert spend_by_key(rows, currency=GBP)[0].name == "Spend"


def test_groups_always_add_up_to_the_spend_total() -> None:
    kinds = ["spend", "fee", "refund", "income", "interest", "transfer", "saving_investing", ""]
    for seed in range(200):
        rng = random.Random(seed)  # noqa: S311 - a fixed-seed test oracle
        rows = [
            krow(
                rng.choice(["", "a", "b", "c"]),
                None if rng.random() < 0.1 else rng.randint(-20000, 20000),
                rng.choice(kinds),
                status=rng.choice(["booked", "booked", "pending"]),
                reporting_currency=rng.choice([GBP, GBP, GBP, "USD"]),
            )
            for _ in range(rng.randint(0, 40))
        ]
        groups = spend_by_key(rows, currency=GBP)
        assert sum(g.spend for g in groups) == totals(rows, currency=GBP).spend, seed
        assert len({g.key for g in groups}) == len(groups), seed


# --- saved (issue #329) ---------------------------------------------------------------------
# Each case also pins `spend` and `moved`, which `saved` must leave exactly as they were.


def test_paired_move_into_tracked_savings_is_saved_once() -> None:
    t = run(
        row(-60000, "saving_investing", account_type="current"),
        row(60000, "saving_investing", account_type="savings"),
    )
    assert t.saved == 60000
    assert (t.spend, t.moved["saving_investing"]) == (0, 0)


def test_unpaired_move_into_untracked_isa_is_saved() -> None:
    t = run(row(-60000, "saving_investing", account_type="current"))
    assert t.saved == 60000
    assert (t.spend, t.moved["saving_investing"]) == (0, -60000)


def test_withdrawal_from_savings_reduces_saved() -> None:
    # The flow stage gives both legs of savings -> current the in-leg's kind: transfer.
    t = run(
        row(-60000, "saving_investing", account_type="current"),
        row(60000, "saving_investing", account_type="savings"),
        row(-25000, "transfer", account_type="savings"),
        row(25000, "transfer", account_type="current"),
    )
    assert t.saved == 35000
    assert (t.spend, t.moved["saving_investing"], t.moved["transfer"]) == (0, 0, 0)


def test_withdrawal_can_take_saved_below_zero() -> None:
    t = run(
        row(-40000, "transfer", account_type="broker"),
        row(40000, "transfer", account_type="current"),
    )
    assert t.saved == -40000
    assert (t.spend, t.moved["transfer"]) == (0, 0)


def test_savings_paying_a_card_is_a_withdrawal() -> None:
    t = run(
        row(-30000, "debt_repayment", account_type="savings"),
        row(30000, "debt_repayment", account_type="card"),
    )
    assert t.saved == -30000
    assert (t.spend, t.moved["debt_repayment"]) == (0, 0)


def test_move_between_savings_accounts_is_not_saved() -> None:
    t = run(
        row(-90000, "saving_investing", account_type="savings"),
        row(90000, "saving_investing", account_type="broker"),
        row(-5000, "saving_investing", account_type="pension"),  # to an untracked fund
    )
    assert t.saved == 0
    assert (t.spend, t.moved["saving_investing"]) == (0, -5000)


def test_interest_and_spend_on_savings_are_not_saved() -> None:
    t = run(
        row(1200, "interest", account_type="savings"),
        row(-800, "fee", account_type="broker"),
        row(5000, "income", account_type="savings"),
    )
    assert t.saved == 0
    assert (t.spend, t.income) == (800, 6200)


def test_unconverted_leg_is_counted_not_saved() -> None:
    t = run(
        row(None, "saving_investing", amount=-60000, account_type="current"),
        row(-70000, "saving_investing", reporting_currency="EUR", account_type="current"),
        row(-1000, "saving_investing", account_type="current"),
    )
    assert (t.saved, t.unconverted) == (1000, 2)
    assert (t.spend, t.moved["saving_investing"]) == (0, -1000)


def test_pending_leg_is_not_saved() -> None:
    t = run(
        row(-60000, "saving_investing", status="pending", account_type="current"),
        row(60000, "saving_investing", status="pending", account_type="savings"),
    )
    assert (t.saved, t.pending_excluded) == (0, 2)
    assert (t.spend, t.moved["saving_investing"]) == (0, 0)


def test_saving_from_an_ordinary_account_counts_once() -> None:
    t = run(row(-2000, "saving_investing", account_type="current"))
    assert t.saved == 2000
    assert (t.spend, t.moved["saving_investing"]) == (0, -2000)


@pytest.mark.parametrize("cls", [TotalRow, CategoryRow, KeyedRow])
def test_row_without_account_type_is_refused(cls: type[TotalRow]) -> None:
    # `saved` depends on the account type, so a caller that leaves it out must fail
    # loudly instead of reading as an ordinary spending account.
    extras: dict[type[TotalRow], dict[str, Any]] = {
        CategoryRow: {"category_id": None},
        KeyedRow: {"key": "k", "name": "k"},
    }
    extra = extras.get(cls, {})
    with pytest.raises(TypeError, match="account_type"):
        cls(-1000, GBP, -1000, "saving_investing", "booked", False, **extra)


# --- unpaired rows on savings, broker and pension accounts (issue #336) --------------------
# The flow stage decides the kind; these run its decision through `totals`, so the rule is
# pinned end to end. An unpaired row is not a move: it stays spend or income, and `saved`
# only changes once it is paired or Eddie's rule gives it a move kind.


def _unpaired(amount: int, account_type: AccountType, hint: str = "") -> TotalRow:
    flow = FlowInput(
        amount=amount,
        account_type=account_type,
        descriptor="SYNTHETIC PAYEE",
        hint=hint,
        pair_in_account_type=None,
        current_reason="",
    )
    kind, reason = classify(flow, frozenset())
    return row(amount, kind, account_type=account_type, needs_review=bool(reason))


@pytest.mark.parametrize("account_type", ["savings", "broker", "pension"])
def test_unpaired_outflow_from_savings_is_spend_and_leaves_saved(account_type: AccountType) -> None:
    r = _unpaired(-25000, account_type)
    assert (r.flow_kind, r.needs_review) == ("spend", False)
    t = run(r)
    assert (t.saved, t.spend, t.income) == (0, 25000, 0)
    assert t.moved == {"transfer": 0, "debt_repayment": 0, "saving_investing": 0}


@pytest.mark.parametrize("account_type", ["savings", "broker", "pension"])
def test_unmatched_transfer_out_of_savings_is_spend_and_leaves_saved(
    account_type: AccountType,
) -> None:
    flow = FlowInput(-25000, account_type, "SYNTHETIC PAYEE", "transfer", None, "")
    assert classify(flow, frozenset()) == ("spend", TRANSFER_UNMATCHED)
    t = run(_unpaired(-25000, account_type, hint="transfer"))
    assert (t.saved, t.spend, t.income, t.needs_review) == (0, 25000, 0, 1)
    assert t.moved == {"transfer": 0, "debt_repayment": 0, "saving_investing": 0}


@pytest.mark.parametrize("hint", ["", "transfer"])
def test_unpaired_inflow_to_savings_is_income_and_leaves_saved(hint: str) -> None:
    r = _unpaired(40000, "savings", hint=hint)
    assert r.flow_kind == "income"
    t = run(r)
    assert (t.saved, t.spend, t.income) == (0, 0, 40000)
    assert t.moved == {"transfer": 0, "debt_repayment": 0, "saving_investing": 0}


def test_unpaired_savings_outflow_beside_a_paired_move_counts_each_once() -> None:
    t = run(
        row(-60000, "saving_investing", account_type="current"),
        row(60000, "saving_investing", account_type="savings"),
        _unpaired(-10000, "savings", hint="transfer"),
        _unpaired(3000, "savings"),
    )
    assert (t.saved, t.spend, t.income) == (60000, 10000, 3000)
    assert t.moved == {"transfer": 0, "debt_repayment": 0, "saving_investing": 0}


def test_rule_marking_a_savings_outflow_as_a_transfer_lowers_saved() -> None:
    # Eddie's rule is how an unpaired withdrawal becomes one: it then leaves spend.
    flow = FlowInput(-25000, "savings", "SYNTHETIC PAYEE", "transfer", None, "", "transfer")
    kind, reason = classify(flow, frozenset())
    assert (kind, reason) == ("transfer", "")
    t = run(row(-25000, kind, account_type="savings"))
    assert (t.saved, t.spend, t.moved["transfer"]) == (-25000, 0, -25000)


# An unpaired outflow from a wealth account whose descriptor names one of Eddie's
# investing institutions is classified `saving_investing` (issue #342). That is money
# moving between two wealth accounts, so it is neither spend nor saved; `moved` shows it.


@pytest.mark.parametrize("account_type", ["savings", "broker", "pension"])
@pytest.mark.parametrize("hint", ["", "transfer"])
def test_wealth_outflow_to_an_investing_institution_is_neither_spend_nor_saved(
    account_type: AccountType, hint: str
) -> None:
    flow = FlowInput(-25000, account_type, "TOP UP SYNTHVEST ISA", hint, None, "")
    kind, reason = classify(flow, frozenset({"synthvest"}))
    assert (kind, reason) == ("saving_investing", "")
    t = run(row(-25000, kind, account_type=account_type))
    assert (t.saved, t.spend, t.income, t.needs_review) == (0, 0, 0, 0)
    assert t.moved == {"transfer": 0, "debt_repayment": 0, "saving_investing": -25000}


def test_wealth_to_investing_outflow_leaves_other_rows_totals_alone() -> None:
    # Beside a deposit from a current account and some spend, the wealth-to-wealth row
    # changes `moved` and nothing else.
    base = [
        row(-60000, "saving_investing", account_type="current"),
        row(60000, "saving_investing", account_type="savings"),
        row(-1200, "spend", account_type="current"),
    ]
    before = run(*base)
    after = run(*base, row(-25000, "saving_investing", account_type="savings"))
    assert (after.saved, after.spend, after.income) == (before.saved, before.spend, 0)
    assert (before.saved, before.spend) == (60000, 1200)
    assert after.moved["saving_investing"] == before.moved["saving_investing"] - 25000


@pytest.mark.parametrize("cls", [TotalRow, CategoryRow, KeyedRow])
@pytest.mark.parametrize("account_type", ["saving", "Savings", ""])
def test_row_with_unknown_account_type_is_refused(cls: type[TotalRow], account_type: str) -> None:
    # A typo would otherwise read as a spending account and quietly change `saved`.
    extras: dict[type[TotalRow], dict[str, Any]] = {
        CategoryRow: {"category_id": None},
        KeyedRow: {"key": "k", "name": "k"},
    }
    with pytest.raises(ValueError, match="account type"):
        cls(
            -1000,
            GBP,
            -1000,
            "saving_investing",
            "booked",
            False,
            account_type=account_type,  # type: ignore[arg-type]
            **extras.get(cls, {}),
        )
