import datetime as dt
from unittest import mock

import pytest
from django.test import override_settings
from django.utils import timezone

from connections.models import Account
from insights.models import Budget
from insights.selectors import budget_limits, month_summary
from ledger.models import Category, Transaction
from tests.factories import AccountFactory, BudgetFactory, CategoryFactory, TransactionFactory

pytestmark = pytest.mark.django_db

_n = 0


@pytest.fixture
def account() -> Account:
    return AccountFactory.create(
        connection__institution__connector_type="file", external_id="a", name="Main"
    )


def _txn(
    account: Account,
    on: dt.date,
    amount: int,
    *,
    category: Category | None = None,
    kind: str = "spend",
    status: str = "booked",
    converted: bool = True,
) -> Transaction:
    global _n
    _n += 1
    return TransactionFactory.create(
        account=account,
        dedupe_hash=f"h{_n}",
        booked_on=on,
        amount=amount,
        currency="GBP",
        amount_reporting=amount if converted else None,
        reporting_currency="GBP" if converted else "",
        flow_kind=kind,
        status=status,
        category=category,
    )


def _budget(category: Category, month: dt.date, limit: int, currency: str = "GBP") -> None:
    BudgetFactory.create(category=category, month=month, limit=limit, currency=currency)


def test_budgets_roll_forward() -> None:
    a = CategoryFactory.create(name="A")
    b = CategoryFactory.create(name="B")
    c = CategoryFactory.create(name="C")
    _budget(a, dt.date(2026, 1, 1), 100)
    _budget(c, dt.date(2026, 1, 1), 70)
    _budget(a, dt.date(2026, 3, 1), 300)
    _budget(b, dt.date(2026, 3, 1), 50, "EUR")
    assert budget_limits(dt.date(2026, 2, 1)) == {a.id: (100, "GBP"), c.id: (70, "GBP")}
    assert budget_limits(dt.date(2026, 3, 1)) == {a.id: (300, "GBP"), b.id: (50, "EUR")}
    # March and April hold exactly March's rows: C, set only in January, is not carried on.
    assert budget_limits(dt.date(2026, 4, 1)) == {a.id: (300, "GBP"), b.id: (50, "EUR")}
    assert c.id not in budget_limits(dt.date(2026, 3, 1))
    assert c.id not in budget_limits(dt.date(2026, 4, 1))
    assert budget_limits(dt.date(2025, 12, 1)) == {}


def test_previous_month_same_day(account: Account) -> None:
    _txn(account, dt.date(2026, 2, 28), -700)
    _txn(account, dt.date(2026, 2, 10), -300)
    _txn(account, dt.date(2026, 3, 31), -50)
    s = month_summary(dt.date(2026, 3, 1), today=dt.date(2026, 3, 31))
    assert s.previous_spend_to_date == 1000
    assert s.totals.spend == 50


def test_previous_month_leap_year_and_mid_month(account: Account) -> None:
    _txn(account, dt.date(2028, 2, 29), -700)
    _txn(account, dt.date(2028, 2, 10), -300)
    s = month_summary(dt.date(2028, 3, 1), today=dt.date(2028, 3, 31))
    assert s.previous_spend_to_date == 1000
    s = month_summary(dt.date(2028, 3, 1), today=dt.date(2028, 3, 15))
    assert s.previous_spend_to_date == 300


def test_past_month_uses_whole_month(account: Account) -> None:
    _txn(account, dt.date(2026, 1, 31), -400)
    _txn(account, dt.date(2026, 2, 1), -900)
    s = month_summary(dt.date(2026, 1, 1), today=dt.date(2026, 3, 5))
    assert s.totals.spend == 400


def test_future_rows_excluded(account: Account) -> None:
    _txn(account, dt.date(2026, 3, 20), -400)
    s = month_summary(dt.date(2026, 3, 1), today=dt.date(2026, 3, 10))
    assert s.totals.spend == 0


@override_settings(TIME_ZONE="Europe/London", USE_TZ=True)
def test_month_summary_uses_local_month(account: Account) -> None:
    # 23:30 UTC on 31 March is 00:30 BST on 1 April, so the local month is April.
    _txn(account, dt.date(2026, 4, 1), -123)
    _txn(account, dt.date(2026, 3, 31), -999)
    now = dt.datetime(2026, 3, 31, 23, 30, tzinfo=dt.UTC)
    with mock.patch("django.utils.timezone.now", return_value=now):
        today = timezone.localdate()
    assert today == dt.date(2026, 4, 1)
    s = month_summary(today.replace(day=1), today=today)
    assert s.totals.spend == 123


def test_categories_top_and_budget_lines(account: Account) -> None:
    parent = CategoryFactory.create(name="Food")
    child = CategoryFactory.create(name="Cafes", parent=parent)
    other = CategoryFactory.create(name="Fun")
    _txn(account, dt.date(2026, 3, 2), -600, category=child)
    _txn(account, dt.date(2026, 3, 3), -100, category=parent)
    _txn(account, dt.date(2026, 3, 4), -700, category=other)
    _txn(account, dt.date(2026, 3, 5), -50)
    _txn(account, dt.date(2026, 3, 5), -80, status="pending")
    _txn(account, dt.date(2026, 3, 5), -80, converted=False)
    _txn(account, dt.date(2026, 3, 6), -10, kind="transfer")
    _budget(parent, dt.date(2026, 3, 1), 1000)
    s = month_summary(dt.date(2026, 3, 1), today=dt.date(2026, 3, 31))
    assert s.by_category == {child.id: 600, parent.id: 700, other.id: 700, None: 50}
    assert s.top_categories == sorted(
        [(parent.id, 700), (other.id, 700), (None, 50)],
        key=lambda kv: (-kv[1], kv[0] is None, kv[0] or 0),
    )
    assert s.top_categories[-1] == (None, 50)
    assert s.uncategorised == 1
    (line,) = s.budgets
    assert (line.category_id, line.spent, line.percent) == (parent.id, 700, 70)
    assert sum(v for k, v in s.top_categories) == s.totals.spend


def test_parent_and_child_budgets_tracked_separately(account: Account) -> None:
    parent = CategoryFactory.create(name="Food")
    child = CategoryFactory.create(name="Cafes", parent=parent)
    _txn(account, dt.date(2026, 3, 2), -600, category=child)
    _txn(account, dt.date(2026, 3, 3), -100, category=parent)
    _budget(parent, dt.date(2026, 3, 1), 1400)
    _budget(child, dt.date(2026, 3, 1), 800)
    s = month_summary(dt.date(2026, 3, 1), today=dt.date(2026, 3, 31))
    lines = {line.category_id: line for line in s.budgets}
    assert (lines[child.id].spent, lines[child.id].percent) == (600, 75)
    assert (lines[parent.id].spent, lines[parent.id].percent) == (700, 50)


def test_top_categories_capped_at_five(account: Account) -> None:
    for i in range(7):
        c = CategoryFactory.create(name=f"C{i}")
        _txn(account, dt.date(2026, 3, 2), -(100 + i), category=c)
    s = month_summary(dt.date(2026, 3, 1), today=dt.date(2026, 3, 31))
    assert len(s.top_categories) == 5
    assert s.top_categories[0][1] == 106


def test_top_categories_tie_puts_uncategorised_last(account: Account) -> None:
    cat = CategoryFactory.create(name="Tied")
    _txn(account, dt.date(2026, 3, 2), -500)
    _txn(account, dt.date(2026, 3, 2), -500, category=cat)
    s = month_summary(dt.date(2026, 3, 1), today=dt.date(2026, 3, 31))
    assert s.top_categories == [(cat.id, 500), (None, 500)]


@pytest.mark.parametrize("day", [2, 15, 31])
def test_budget_limits_rejects_a_month_not_on_the_1st(day: int) -> None:
    with pytest.raises(ValueError, match="1st"):
        budget_limits(dt.date(2026, 1, day))


@pytest.mark.parametrize("day", [2, 15, 31])
def test_month_summary_rejects_a_month_not_on_the_1st(day: int) -> None:
    with pytest.raises(ValueError, match="1st"):
        month_summary(dt.date(2026, 1, day), today=dt.date(2026, 2, 10))


@pytest.mark.parametrize("report", ["summary_report", "budget_report", "widget"])
def test_a_category_deleted_mid_request_gets_a_fallback_name(account: Account, report: str) -> None:
    # The month's sums are taken, then the category goes before its name is looked up.
    import insights.selectors as selectors

    food = CategoryFactory.create(name="Food")
    today = dt.date(2026, 3, 31)
    _txn(account, dt.date(2026, 3, 2), -600, category=food)
    _budget(food, dt.date(2026, 3, 1), 1000)
    real = selectors.month_summary

    def then_delete(*args: object, **kwargs: object) -> selectors.MonthSummary:
        summary = real(*args, **kwargs)  # type: ignore[arg-type]
        Transaction.objects.filter(category=food).update(category=None)
        Budget.objects.filter(category=food).delete()
        food.delete()
        return summary

    with mock.patch.object(selectors, "month_summary", then_delete):
        if report == "widget":
            names = [c.name for c in selectors.widget(today).top_categories]
        elif report == "summary_report":
            r = selectors.summary_report(dt.date(2026, 3, 1), today=today)
            names = [c.name for c in r.top_categories] + [b.category.name for b in r.budgets]
        else:
            b = selectors.budget_report(dt.date(2026, 3, 1), today=today)
            names = [line.category.name for line in b.lines]
    assert names and set(names) == {selectors.MISSING_CATEGORY}


def test_paired_move_into_tracked_savings_is_saved(account: Account) -> None:
    # Issue #329: both legs are saving_investing, so `moved` nets to zero; `saved` must not.
    savings = AccountFactory.create(type=Account.Type.SAVINGS, name="Pot")
    day = dt.date(2026, 3, 10)
    _txn(account, day, -60000, kind="saving_investing")
    _txn(savings, day, 60000, kind="saving_investing")
    _txn(savings, day, -10000, kind="transfer")
    _txn(account, day, 10000, kind="transfer")

    s = month_summary(dt.date(2026, 3, 1), today=dt.date(2026, 3, 31))

    assert s.totals.saved == 50000
    assert s.totals.moved == {"transfer": 0, "debt_repayment": 0, "saving_investing": 0}
