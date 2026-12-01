"""Pure push wording: `render(type, facts)` turns resolved facts into a title, body and link.

Never a merchant, a description or an account number goes in the text (spec M5 section 4.3).
Extra keys in `facts` are ignored. Amounts are minor units, shown as `312.40 GBP`.
Facts per type: payload keys the queues already write, plus names task 3.4 resolves (marked +).

- budget_threshold: threshold (80 or 100), spent, limit, currency, month (YYYY-MM), +category
- large_transaction: transaction_id, +amount (minor, shown without its sign), +currency,
  +category (name or None)
- sync_issue: institution, code
- weekly_digest: spend (the week), currency, +month_spend (month so far), +month_name
- month_end: month (YYYY-MM), spend, currency, saved (net paid into savings and investing),
  moved (dict of signed nets). Rows queued before `saved` existed fall back to the
  `saving_investing` net, negated, as money paid into savings is an outflow. "saved" is left
  out of the text unless positive
- pension_reminder: month (YYYY-MM)
- subscription_new, subscription_price: +amount, +currency, +period ("week", "month", "year")
- promo_ending: promo_ends_on (ISO date), +days_left (from the send date), +promo_apr (a Decimal
  percentage, e.g. 1.900), +account_type (a name such as "Card")
- widget_refresh: none. A background push: empty text and no link.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from spending.money import minor_exponent

ROUTES = frozenset(
    {"home", "transactions", "budgets", "inbox", "wealth", "subscriptions", "connections"}
)

_MONTHS = (
    "January",
    "February",
    "March",
    "April",
    "May",
    "June",
    "July",
    "August",
    "September",
    "October",
    "November",
    "December",
)
_SHORT = tuple(m[:3] for m in _MONTHS)

_SYNC_REASONS = {
    "reauth_required": "Consent expired: renew in BankSync",
}
_GENERIC_SYNC_REASON = "The last sync failed, check Connections"


@dataclass(frozen=True)
class Message:
    title: str
    body: str
    link: str


def link(route: str, *, id: int | str | None = None, month: str | None = None) -> str:
    if route not in ROUTES:
        raise ValueError(f"unknown route: {route!r}")
    url = f"spending://{route}"
    if id is not None:
        url += f"/{id}"
    if month is not None:
        url += f"?month={month}"
    return url


def format_amount(minor: int, currency: str) -> str:
    exponent = minor_exponent(currency)
    sign = "-" if minor < 0 else ""
    major, fraction = divmod(abs(minor), 10**exponent)
    text = f"{major:,}"
    if exponent:
        text += f".{fraction:0{exponent}d}"
    return f"{sign}{text} {currency}"


def _month_name(month: str) -> str:
    return _MONTHS[int(month[5:7]) - 1]


def _money(facts: Mapping[str, object], key: str) -> str:
    return format_amount(int(facts[key]), str(facts["currency"]))  # type: ignore[call-overload]


def _budget(facts: Mapping[str, object]) -> Message:
    month = str(facts["month"])
    return Message(
        f"{facts['category']}: {facts['threshold']}% of budget",
        f"{_money(facts, 'spent')} of {_money(facts, 'limit')} this month",
        link("budgets", month=month),
    )


def _large(facts: Mapping[str, object]) -> Message:
    amount = format_amount(abs(int(facts["amount"])), str(facts["currency"]))  # type: ignore[call-overload]
    body = f"{amount} · {facts['category']}" if facts.get("category") else amount
    return Message("Large transaction", body, link("transactions", id=facts["transaction_id"]))  # type: ignore[arg-type]


def _sync(facts: Mapping[str, object]) -> Message:
    reason = _SYNC_REASONS.get(str(facts.get("code")), _GENERIC_SYNC_REASON)
    return Message(f"{facts['institution']} isn't syncing", reason, link("connections"))


def _weekly(facts: Mapping[str, object]) -> Message:
    body = (
        f"Spent {_money(facts, 'spend')}; "
        f"{_money(facts, 'month_spend')} so far in {facts['month_name']}"
    )
    return Message("Your week", body, link("home"))


def _month_end(facts: Mapping[str, object]) -> Message:
    month = str(facts["month"])
    moved = facts.get("moved")
    saved = 0
    if "saved" in facts:
        saved = int(facts["saved"])  # type: ignore[call-overload]
    elif isinstance(moved, Mapping):
        saved = -int(moved.get("saving_investing", 0))
    body = f"Spent {_money(facts, 'spend')}"
    if saved > 0:
        body += f", saved {format_amount(saved, str(facts['currency']))}"
    return Message(f"{_month_name(month)} recap", body, link("home", month=month))


def _pension(facts: Mapping[str, object]) -> Message:
    return Message("Pension balance due", "Enter this month's balance", link("wealth"))


def _subscription_new(facts: Mapping[str, object]) -> Message:
    body = f"{_money(facts, 'amount')} every {facts['period']}"
    return Message("New subscription", body, link("subscriptions"))


def _subscription_price(facts: Mapping[str, object]) -> Message:
    body = f"Now {_money(facts, 'amount')} every {facts['period']}"
    return Message("Subscription price change", body, link("subscriptions"))


def _rate(value: object) -> str:
    """A percentage without trailing zeros: 0.000 is "0%", 1.900 is "1.9%"."""
    text = f"{Decimal(str(value)):f}"
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return f"{text}%"


def _promo(facts: Mapping[str, object]) -> Message:
    ends = date.fromisoformat(str(facts["promo_ends_on"]))
    days = int(facts["days_left"])  # type: ignore[call-overload]
    left = {0: "ends today", 1: "1 day left"}.get(days, f"{days} days left")
    return Message(
        f"{_rate(facts['promo_apr'])} rate ends {ends.day} {_SHORT[ends.month - 1]}",
        f"{facts['account_type']} · {left}",
        link("wealth"),
    )


def _widget(facts: Mapping[str, object]) -> Message:
    return Message("", "", "")


_RENDERERS = {
    "budget_threshold": _budget,
    "large_transaction": _large,
    "sync_issue": _sync,
    "weekly_digest": _weekly,
    "month_end": _month_end,
    "pension_reminder": _pension,
    "subscription_new": _subscription_new,
    "subscription_price": _subscription_price,
    "promo_ending": _promo,
    "widget_refresh": _widget,
}


def render(type: str, facts: Mapping[str, object]) -> Message:
    try:
        renderer = _RENDERERS[type]
    except KeyError:
        raise ValueError(f"unknown notification type: {type!r}") from None
    return renderer(facts)
