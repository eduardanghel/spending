"""Read layer for insights. Models and domain only (architecture section 3)."""

from calendar import monthrange
from collections.abc import Collection
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal

from django.conf import settings
from django.db.models import Max, Min, Q
from django.utils import timezone

from connections.models import Account, BalanceSnapshot
from insights.domain import debt, subscriptions
from insights.domain.budgets import BudgetLine, budget_lines, percent, unbudgeted_spend
from insights.domain.debt import Projection, Terms
from insights.domain.networth import (
    GROUP_OF,
    AccountMeta,
    NetWorthDay,
    SnapshotPoint,
    series,
    thin,
)
from insights.models import Budget, Subscription
from ledger import selectors as ledger_selectors
from ledger.domain.fx import to_reporting
from ledger.domain.totals import (
    CategoryRow,
    Totals,
    contributes_to_spend,
    spend_by_category,
    totals,
)
from ledger.models import Category, Transaction

# Days back from today; None means from the earliest snapshot.
RANGES: dict[str, int | None] = {"1m": 30, "3m": 91, "1y": 365, "all": None}


def net_worth(
    start: date, end: date, *, account_ids: Collection[int] | None = None
) -> list[NetWorthDay]:
    """Daily net worth from `start` to `end`, optionally for some accounts only.

    Snapshots from before `start` are loaded too, because they carry forward into it, and
    so are ones after `end`: an inactive account counts up to its last snapshot overall.
    """
    accounts = Account.objects.select_related("connection__institution")
    if account_ids is not None:
        accounts = accounts.filter(id__in=account_ids)
    metas = [
        AccountMeta(
            account_id=a.id,
            group=GROUP_OF[a.type],
            country=a.connection.institution.country,
            is_active=a.is_active,
        )
        for a in accounts
    ]
    rows = BalanceSnapshot.objects.filter(account_id__in=[m.account_id for m in metas]).values_list(
        "account_id", "as_of", "amount_reporting", "reporting_currency"
    )
    points = [SnapshotPoint(*row) for row in rows]
    return series(points, metas, start=start, end=end, currency=settings.REPORTING_CURRENCY)


@dataclass(frozen=True, slots=True)
class Amount:
    amount: int
    currency: str


@dataclass(frozen=True, slots=True)
class NetWorthPoint:
    day: date
    total: int
    currency: str
    unconverted: int


@dataclass(frozen=True, slots=True)
class NetWorthLatest:
    day: date
    by_group: dict[str, Amount]
    by_country: dict[str, Amount]
    unconverted: int


@dataclass(frozen=True, slots=True)
class NetWorthReport:
    currency: str
    series: list[NetWorthPoint]  # thinned for long ranges
    latest: NetWorthLatest | None  # the last day of the unthinned series


def net_worth_report(range_key: str, today: date) -> NetWorthReport:
    """Net worth over one of `RANGES`, ending today. `all` starts at the first snapshot."""
    currency = settings.REPORTING_CURRENCY
    days_back = RANGES[range_key]
    if days_back is not None:
        start = today - timedelta(days=days_back)
    else:
        first = BalanceSnapshot.objects.aggregate(m=Min("as_of"))["m"]
        if first is None or first > today:
            return NetWorthReport(currency, [], None)
        start = first
    days = net_worth(start, today)
    last = days[-1]
    return NetWorthReport(
        currency,
        [NetWorthPoint(d.day, d.total, currency, d.unconverted) for d in thin(days)],
        NetWorthLatest(
            last.day,
            {k: Amount(v, currency) for k, v in last.by_group.items()},
            {k: Amount(v, currency) for k, v in last.by_country.items()},
            last.unconverted,
        ),
    )


@dataclass(frozen=True, slots=True)
class DebtLine:
    account_id: int
    name: str
    currency: str
    owed: int
    terms: Terms | None
    monthly_payment: int | None
    projection: Projection | None
    promo_warning: bool
    # Each amount above in `reporting_currency` at the current rate: None when the amount
    # is unknown or there is no rate. `unconverted` counts the ones missing for want of a rate.
    reporting_currency: str
    owed_reporting: int | None
    monthly_payment_reporting: int | None
    min_payment_reporting: int | None
    balance_at_promo_end_reporting: int | None
    total_interest_reporting: int | None
    unconverted: int


def debts(today: date, *, account_ids: Collection[int] | None = None) -> list[DebtLine]:
    """Active cards and loans with a balance, with payoff projections where terms are known.

    Amounts are in each account's own currency, and each is also converted once into the
    reporting currency at the current rate. The monthly payment is the average paydown
    over the last three complete months, or the minimum payment when there is no history.
    """
    accounts = Account.objects.filter(
        is_active=True, type__in=[Account.Type.CARD, Account.Type.LOAN]
    ).select_related("debt_terms")
    if account_ids is not None:
        accounts = accounts.filter(id__in=account_ids)
    accounts = accounts.order_by("name", "id")
    by_account: dict[int, list[tuple[date, int]]] = {}
    for account_id, as_of, amount in BalanceSnapshot.objects.filter(
        account_id__in=accounts.values("id"), as_of__lte=today
    ).values_list("account_id", "as_of", "amount"):
        by_account.setdefault(account_id, []).append((as_of, amount))
    ends = debt.month_ends(today)
    listed = list(accounts)
    reporting = settings.REPORTING_CURRENCY
    rates = ledger_selectors.current_rates({a.currency for a in listed}, today)
    lines: list[DebtLine] = []
    for account in listed:
        points = by_account.get(account.id)
        latest = debt.carried(points, today) if points else None
        if latest is None:
            continue
        owed = -latest
        month_end_owed = [-c for e in ends if (c := debt.carried(points or [], e)) is not None]
        row = getattr(account, "debt_terms", None)
        terms = row.as_terms() if row else None
        payment = debt.repayment(month_end_owed, terms.min_payment if terms else None)
        projection = debt.project(owed, terms, payment, today=today) if terms else None
        originals = (
            owed,
            payment,
            terms.min_payment if terms else None,
            projection.balance_at_promo_end if projection else None,
            projection.total_interest if projection else None,
        )
        converted = [to_reporting(v, account.currency, rates, reporting) for v in originals]
        lines.append(
            DebtLine(
                account_id=account.id,
                name=account.name,
                currency=account.currency,
                owed=owed,
                terms=terms,
                monthly_payment=payment,
                projection=projection,
                promo_warning=terms is not None and debt.promo_warning(terms, today),
                reporting_currency=reporting,
                owed_reporting=converted[0],
                monthly_payment_reporting=converted[1],
                min_payment_reporting=converted[2],
                balance_at_promo_end_reporting=converted[3],
                total_interest_reporting=converted[4],
                unconverted=_unconverted(*zip(originals, converted, strict=True)),
            )
        )
    return lines


TOP_CATEGORY_COUNT = 5


@dataclass(frozen=True, slots=True)
class MonthSummary:
    month: date
    currency: str
    totals: Totals
    previous_spend_to_date: int
    by_category: dict[int | None, int]
    top_categories: list[tuple[int | None, int]]
    budgets: list[BudgetLine]
    uncategorised: int


def _require_month_start(month: date) -> None:
    # A mid-month date would quietly total from that day on, or miss its month's budgets.
    if month.day != 1:
        raise ValueError(f"month must be the 1st of a month, got {month.isoformat()}")


def budget_limits(month: date) -> dict[int, tuple[int, str]]:
    """`month` must be the 1st. Its own budgets, else the newest earlier month's (not copied).

    A row with no limit marks a removed budget. It counts as the month having its own rows,
    so a roll-forward stops there, but it gives no limit."""
    _require_month_start(month)
    own = Budget.objects.filter(month=month)
    if not own.exists():
        latest = Budget.objects.filter(month__lt=month).aggregate(m=Max("month"))["m"]
        if latest is None:
            return {}
        own = Budget.objects.filter(month=latest)
    return {
        cid: (limit, cur)
        for cid, limit, cur in own.values_list("category_id", "limit", "currency")
        if limit is not None
    }


def _category_rows(start: date, end: date) -> list[CategoryRow]:
    values = Transaction.objects.filter(booked_on__gte=start, booked_on__lte=end).values_list(
        "amount_reporting",
        "reporting_currency",
        "amount",
        "flow_kind",
        "status",
        "needs_review",
        "category_id",
    )
    return [CategoryRow(*v) for v in values]


def totals_between(start: date, end: date) -> Totals:
    """Totals over booked and pending rows from `start` to `end`, both included."""
    return totals(_category_rows(start, end), currency=settings.REPORTING_CURRENCY)


def month_summary(month: date, *, today: date) -> MonthSummary:
    """Spend, income and budgets from the 1st of `month` up to today (or its last day)."""
    _require_month_start(month)
    currency = settings.REPORTING_CURRENCY
    end = min(today, month.replace(day=monthrange(month.year, month.month)[1]))
    rows = _category_rows(month, end)

    prev_last = month - timedelta(days=1)
    prev_start = prev_last.replace(day=1)
    prev_end = prev_start.replace(day=min(end.day, prev_last.day))
    previous = totals_between(prev_start, prev_end)

    parents = dict(Category.objects.values_list("id", "parent_id"))
    by_category = spend_by_category(rows, parents=parents, currency=currency)
    ranked = sorted(
        (
            (key, value)
            for key, value in by_category.items()
            if value > 0 and (key is None or parents.get(key) is None)
        ),
        key=lambda kv: (-kv[1], kv[0] is None, kv[0] or 0),
    )
    uncategorised = sum(
        1 for r in rows if r.category_id is None and contributes_to_spend(r, currency)
    )
    return MonthSummary(
        month=month,
        currency=currency,
        totals=totals(rows, currency=currency),
        previous_spend_to_date=previous.spend,
        by_category=by_category,
        top_categories=ranked[:TOP_CATEGORY_COUNT],
        budgets=budget_lines(budget_limits(month), by_category, currency),
        uncategorised=uncategorised,
    )


# --- review inbox (spec S4.4) ---------------------------------------------------------------

_PREFIXES = ("sub", "txn")
# A price rise is a question only while the series is still tracked (new or active).
WAITING_SUBSCRIPTIONS = Q(status=Subscription.Status.NEW) | Q(
    price_rise_pending=True,
    status__in=[Subscription.Status.NEW, Subscription.Status.ACTIVE],
)


@dataclass(frozen=True, slots=True)
class ReviewItem:
    """One thing waiting on Eddie. `id` is opaque to callers: `txn:<id>` or `sub:<id>`.

    `amount` is signed minor units of `currency`; a subscription's is negative (money out).
    `amount_reporting` is the same in `reporting_currency`, or None when there is no rate:
    a transaction's as the FX stage stored it, a subscription's at the current rate.
    """

    id: str
    kind: str
    created: date
    transaction_id: int | None
    subscription_id: int | None
    merchant: str
    amount: int
    currency: str
    suggestion_id: int | None
    confidence: Decimal | None
    amount_reporting: int | None
    reporting_currency: str


SortKey = tuple[int, str, int]


def _key(created: date, item_id: str) -> SortKey:
    """Newest first; on the same day subscriptions before transactions, then higher id first."""
    prefix, sep, number = item_id.partition(":")
    if not sep or prefix not in _PREFIXES or not number.isdigit():
        raise ValueError("malformed review item id")
    return (-created.toordinal(), prefix, -int(number))


def cursor(item: ReviewItem) -> str:
    """The `before` value that asks for the items after this one."""
    return f"{item.created.isoformat()}|{item.id}"


def _parse_cursor(before: str) -> SortKey:
    day, sep, item_id = before.partition("|")
    if not sep:
        raise ValueError("malformed review cursor")
    return _key(date.fromisoformat(day), item_id)


def validate_cursor(before: str) -> None:
    """Raise `ValueError` if `before` is not a cursor `cursor()` could have made."""
    _parse_cursor(before)


def new_charge_size(sub: Subscription) -> int:
    """The size of the charge that raised a subscription's price, else its typical amount.

    The inbox shows this size and confirming the rise accepts it, so both read it here.
    """
    if sub.price_rise_on is None:
        return sub.typical_amount
    charges = ledger_selectors.spend_on(sub.price_rise_on, sub.currency)
    size = subscriptions.new_charge_size(sub.merchant, charges)
    return sub.typical_amount if size is None else size


def _subscription_item(sub: Subscription, rates: dict[str, Decimal]) -> ReviewItem:
    if sub.price_rise_pending:
        kind, created = "subscription_price", sub.price_rise_on or sub.last_seen
        size = new_charge_size(sub)
    else:
        kind, created = "subscription_new", sub.last_seen
        size = sub.typical_amount
    return ReviewItem(
        id=f"sub:{sub.id}",
        kind=kind,
        created=created,
        transaction_id=None,
        subscription_id=sub.id,
        merchant=sub.merchant,
        amount=-size,
        currency=sub.currency,
        suggestion_id=None,
        confidence=None,
        amount_reporting=to_reporting(-size, sub.currency, rates, settings.REPORTING_CURRENCY),
        reporting_currency=settings.REPORTING_CURRENCY,
    )


def _all_review_items(today: date) -> list[ReviewItem]:
    items = [
        ReviewItem(
            id=f"txn:{row.id}",
            kind=row.review_reason or "category",
            created=row.booked_on,
            transaction_id=row.id,
            subscription_id=None,
            merchant=row.merchant,
            amount=row.amount,
            currency=row.currency,
            suggestion_id=row.suggestion_id,
            confidence=row.confidence,
            amount_reporting=row.amount_reporting,
            reporting_currency=settings.REPORTING_CURRENCY,
        )
        for row in ledger_selectors.review_rows()
    ]
    subs = list(Subscription.objects.filter(WAITING_SUBSCRIPTIONS))
    rates = ledger_selectors.current_rates({s.currency for s in subs}, today)
    items += [_subscription_item(s, rates) for s in subs]
    items.sort(key=lambda i: _key(i.created, i.id))
    return items


def _after(items: list[ReviewItem], before: str | None) -> list[ReviewItem]:
    if before is None:
        return items
    after = _parse_cursor(before)
    return [i for i in items if _key(i.created, i.id) > after]


def review_items(
    *, limit: int = 50, before: str | None = None, today: date | None = None
) -> list[ReviewItem]:
    """Up to `limit` waiting items, newest first, starting after the `before` cursor.

    `before` comes from `cursor()` on the last item of the previous page, and still works
    if that item has been resolved since. A malformed cursor raises `ValueError`. Every
    waiting item is loaded and sorted in Python, which is fine at one person's scale.
    `today` (default: the local date) picks the rate subscription amounts convert at.
    """
    return _after(_all_review_items(today or timezone.localdate()), before)[:limit]


@dataclass(frozen=True, slots=True)
class ReviewInbox:
    """One page of the inbox, the cursor for the next (None on the last), and inbox-wide
    `count` and `unconverted`, all read from the same list of waiting items."""

    page: list[ReviewItem]
    next_cursor: str | None
    count: int
    unconverted: int


def review_inbox(*, limit: int, before: str | None, today: date | None = None) -> ReviewInbox:
    """A page of `review_items` with the inbox's totals, built from one read of the inbox.

    Building the list once means the page, `count` and `unconverted` can't disagree because
    a row changed between separate reads.
    """
    items = _all_review_items(today or timezone.localdate())
    rest = _after(items, before)
    page = rest[:limit]
    return ReviewInbox(
        page=page,
        next_cursor=cursor(page[-1]) if len(rest) > limit else None,
        count=len(items),
        unconverted=_unconverted_items(items),
    )


def review_count() -> int:
    """How many items `review_items` lists in total: the inbox badge."""
    return (
        ledger_selectors.review_row_count()
        + Subscription.objects.filter(WAITING_SUBSCRIPTIONS).count()
    )


def review_unconverted(*, today: date | None = None) -> int:
    """How many waiting items have no amount in the reporting currency, inbox-wide."""
    return _unconverted_items(_all_review_items(today or timezone.localdate()))


def _unconverted_items(items: list[ReviewItem]) -> int:
    return sum(1 for i in items if i.amount_reporting is None)


UNCATEGORISED = "Uncategorised"
# A category deleted between the month's sums and the name lookup.
MISSING_CATEGORY = "Deleted category"
WIDGET_CATEGORY_COUNT = 3


@dataclass(frozen=True, slots=True)
class NamedCategory:
    id: int | None
    name: str


@dataclass(frozen=True, slots=True)
class TopCategory:
    id: int | None
    name: str
    spend: int
    currency: str


@dataclass(frozen=True, slots=True)
class BudgetItem:
    category: NamedCategory
    limit: int
    limit_currency: str
    spent: int
    spent_currency: str
    percent: int | None
    status: str


@dataclass(frozen=True, slots=True)
class SummaryReport:
    month: date
    currency: str
    spend: int
    income: int
    previous_spend_to_date: int
    moved: dict[str, Amount]
    top_categories: list[TopCategory]
    budgets: list[BudgetItem]
    unconverted: int
    pending_excluded: int
    uncategorised: int
    review_count: int


@dataclass(frozen=True, slots=True)
class Widget:
    month_spend: int
    currency: str
    budget_percent: int | None
    top_categories: list[TopCategory]


def _names(ids: Collection[int | None]) -> dict[int | None, str]:
    """A name for every id asked for, even one whose category has just been deleted."""
    names: dict[int | None, str] = {i: MISSING_CATEGORY for i in ids}
    names[None] = UNCATEGORISED
    names.update(
        Category.objects.filter(id__in=[i for i in ids if i is not None]).values_list("id", "name")
    )
    return names


def _top(summary: MonthSummary, count: int) -> list[TopCategory]:
    ranked = summary.top_categories[:count]
    names = _names([cid for cid, _ in ranked])
    return [TopCategory(cid, names[cid], spend, summary.currency) for cid, spend in ranked]


def summary_report(month: date, *, today: date) -> SummaryReport:
    """`month_summary` with category names and the review count, ready to serialise."""
    s = month_summary(month, today=today)
    names = _names([line.category_id for line in s.budgets])
    return SummaryReport(
        month=s.month,
        currency=s.currency,
        spend=s.totals.spend,
        income=s.totals.income,
        previous_spend_to_date=s.previous_spend_to_date,
        moved={kind: Amount(v, s.currency) for kind, v in s.totals.moved.items()},
        top_categories=_top(s, TOP_CATEGORY_COUNT),
        budgets=[
            BudgetItem(
                NamedCategory(line.category_id, names[line.category_id]),
                line.limit,
                line.currency,
                line.spent,
                s.currency,
                line.percent,
                line.status,
            )
            for line in s.budgets
        ],
        unconverted=s.totals.unconverted,
        pending_excluded=s.totals.pending_excluded,
        uncategorised=s.uncategorised,
        review_count=review_count(),
    )


@dataclass(frozen=True, slots=True)
class BudgetReportLine:
    category: NamedCategory
    limit: int | None
    limit_currency: str | None
    spent: int
    spent_currency: str
    percent: int | None
    status: str


@dataclass(frozen=True, slots=True)
class BudgetReport:
    month: date
    currency: str
    lines: list[BudgetReportLine]
    unconverted: int
    pending_excluded: int


def budget_report(month: date, *, today: date) -> BudgetReport:
    """Budgeted categories (rolled forward), then top-level categories with spend no budget
    line already shows."""
    s = month_summary(month, today=today)
    parents = dict(Category.objects.values_list("id", "parent_id"))
    budgeted = {line.category_id for line in s.budgets}
    unbudgeted = sorted(
        unbudgeted_spend(s.by_category, parents, budgeted).items(),
        key=lambda kv: (-kv[1], kv[0]),
    )
    names = _names([*budgeted, *(cid for cid, _ in unbudgeted)])
    lines = [
        BudgetReportLine(
            NamedCategory(line.category_id, names[line.category_id]),
            line.limit,
            line.currency,
            line.spent,
            s.currency,
            line.percent,
            line.status,
        )
        for line in s.budgets
    ]
    lines += [
        BudgetReportLine(
            NamedCategory(cid, names[cid]), None, None, spent, s.currency, None, "unbudgeted"
        )
        for cid, spent in unbudgeted
    ]
    return BudgetReport(
        month=s.month,
        currency=s.currency,
        lines=lines,
        unconverted=s.totals.unconverted,
        pending_excluded=s.totals.pending_excluded,
    )


def widget(today: date) -> Widget:
    """This month's spend, its share of the budget, and the top three categories."""
    s = month_summary(today.replace(day=1), today=today)
    parents = dict(Category.objects.values_list("id", "parent_id"))
    budgeted = {line.category_id for line in s.budgets if line.status == "ok"}
    # A child's budget sits inside its parent's, so counting both would count it twice.
    limit_sum = sum(
        line.limit
        for line in s.budgets
        if line.status == "ok" and parents.get(line.category_id) not in budgeted
    )
    return Widget(
        month_spend=s.totals.spend,
        currency=s.currency,
        budget_percent=percent(s.totals.spend, limit_sum) if limit_sum > 0 else None,
        top_categories=_top(s, WIDGET_CATEGORY_COUNT),
    )


@dataclass(frozen=True, slots=True)
class SubscriptionLine:
    id: int
    merchant: str
    interval_days: int
    typical_amount: int
    currency: str
    last_seen: date
    status: str
    price_rise_pending: bool
    monthly_equivalent: int
    # The two amounts in `reporting_currency` at the current rate; None with no rate.
    typical_reporting: int | None
    monthly_equivalent_reporting: int | None
    reporting_currency: str
    unconverted: int  # how many of the line's amounts have no reporting value


def _unconverted(*pairs: tuple[int | None, int | None]) -> int:
    """How many (original, reporting) pairs have an original but no reporting value."""
    return sum(1 for original, reporting in pairs if original is not None and reporting is None)


def subscriptions_list(*, today: date | None = None) -> list[SubscriptionLine]:
    """Every subscription, by merchant then id. `today` (default: the local date) picks the
    rate the reporting amounts convert at."""
    subs = list(Subscription.objects.order_by("merchant", "id"))
    reporting = settings.REPORTING_CURRENCY
    rates = ledger_selectors.current_rates(
        {s.currency for s in subs}, today or timezone.localdate()
    )
    lines = []
    for s in subs:
        monthly = subscriptions.monthly_equivalent(s.typical_amount, s.interval_days)
        typical_reporting = to_reporting(s.typical_amount, s.currency, rates, reporting)
        monthly_reporting = to_reporting(monthly, s.currency, rates, reporting)
        lines.append(
            SubscriptionLine(
                id=s.id,
                merchant=s.merchant,
                interval_days=s.interval_days,
                typical_amount=s.typical_amount,
                currency=s.currency,
                last_seen=s.last_seen,
                status=s.status,
                price_rise_pending=s.price_rise_pending,
                monthly_equivalent=monthly,
                typical_reporting=typical_reporting,
                monthly_equivalent_reporting=monthly_reporting,
                reporting_currency=reporting,
                unconverted=_unconverted(
                    (s.typical_amount, typical_reporting), (monthly, monthly_reporting)
                ),
            )
        )
    return lines
