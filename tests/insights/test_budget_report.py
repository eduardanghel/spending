import datetime as dt

import pytest

from connections.models import Account, Connection, Institution
from insights.models import Budget
from insights.selectors import BudgetReportLine, budget_report, month_summary
from ledger.models import Category, Transaction

pytestmark = pytest.mark.django_db

MARCH = dt.date(2026, 3, 1)
TODAY = dt.date(2026, 3, 20)
_n = 0


@pytest.fixture
def account() -> Account:
    inst = Institution.objects.create(name="Bank", country="GB", connector_type="file")
    conn = Connection.objects.create(institution=inst, status="active")
    return Account.objects.create(
        connection=conn, external_id="a", name="Main", type="current", currency="GBP"
    )


def _spend(account: Account, amount: int, category: Category | None) -> None:
    global _n
    _n += 1
    Transaction.objects.create(
        account=account,
        dedupe_hash=f"r{_n}",
        booked_on=dt.date(2026, 3, 5),
        amount=-amount,
        currency="GBP",
        amount_reporting=-amount,
        reporting_currency="GBP",
        flow_kind="spend",
        status="booked",
        category=category,
    )


def _budget(category: Category, limit: int, currency: str = "GBP") -> None:
    Budget.objects.create(category=category, month=MARCH, limit=limit, currency=currency)


def _spent(lines: list[BudgetReportLine], status: str | None = None) -> dict[int | None, int]:
    return {
        line.category.id: line.spent for line in lines if status is None or line.status == status
    }


def test_parent_line_holds_only_the_unbudgeted_childs_spend(account: Account) -> None:
    food = Category.objects.create(name="Test Food")
    groceries = Category.objects.create(name="Groceries", parent=food)
    takeaway = Category.objects.create(name="Takeaway", parent=food)
    _budget(groceries, 10000)
    _spend(account, 3000, groceries)
    _spend(account, 1200, takeaway)
    report = budget_report(MARCH, today=TODAY)
    assert _spent(report.lines) == {groceries.id: 3000, food.id: 1200}
    assert _spent(report.lines, "unbudgeted") == {food.id: 1200}


def test_parent_whose_spend_is_all_budgeted_children_has_no_line(account: Account) -> None:
    food = Category.objects.create(name="Test Food")
    groceries = Category.objects.create(name="Groceries", parent=food)
    takeaway = Category.objects.create(name="Takeaway", parent=food)
    _budget(groceries, 10000)
    _budget(takeaway, 10000, "EUR")  # its line still shows the spend, so it still counts
    _spend(account, 3000, groceries)
    _spend(account, 1200, takeaway)
    report = budget_report(MARCH, today=TODAY)
    assert _spent(report.lines) == {groceries.id: 3000, takeaway.id: 1200}


def test_refunded_budgeted_child_leaves_the_other_childs_spend(account: Account) -> None:
    food = Category.objects.create(name="Test Food")
    groceries = Category.objects.create(name="Groceries", parent=food)
    takeaway = Category.objects.create(name="Takeaway", parent=food)
    _budget(groceries, 10000)
    _spend(account, -800, groceries)  # a refund larger than this month's grocery spend
    _spend(account, 1200, takeaway)
    report = budget_report(MARCH, today=TODAY)
    assert _spent(report.lines) == {groceries.id: -800, food.id: 1200}


def test_lines_never_count_a_row_twice(account: Account) -> None:
    food = Category.objects.create(name="Test Food")
    groceries = Category.objects.create(name="Groceries", parent=food)
    takeaway = Category.objects.create(name="Takeaway", parent=food)
    travel = Category.objects.create(name="Test Travel")
    trains = Category.objects.create(name="Trains", parent=travel)
    home = Category.objects.create(name="Test Home")
    _budget(groceries, 10000)
    _budget(trains, 5000)
    _spend(account, 3000, groceries)
    _spend(account, 1200, takeaway)
    _spend(account, 450, food)
    _spend(account, 2000, trains)
    _spend(account, 900, home)
    _spend(account, 333, None)
    report = budget_report(MARCH, today=TODAY)
    s = month_summary(MARCH, today=TODAY)
    parents = dict(Category.objects.values_list("id", "parent_id"))
    # The month's category spend: each top-level rollup once, uncategorised left out.
    categorised = sum(
        v for cid, v in s.by_category.items() if cid is not None and parents[cid] is None
    )
    assert categorised == 3000 + 1200 + 450 + 2000 + 900
    assert sum(line.spent for line in report.lines) == categorised
    assert _spent(report.lines, "unbudgeted") == {food.id: 1650, home.id: 900}
    assert travel.id not in _spent(report.lines)
