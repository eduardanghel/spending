import json
from decimal import Decimal
from pathlib import Path

import pytest

from notify.domain.messages import ROUTES, format_amount, link, render

SECRETS = {"merchant": "ZZTOPSECRET", "description": "QQHIDDEN"}

FACTS: dict[str, dict[str, object]] = {
    "budget_threshold": {
        "category": "Eating out",
        "threshold": 80,
        "spent": 24000,
        "limit": 30000,
        "currency": "GBP",
        "month": "2026-11",
    },
    "large_transaction": {
        "transaction_id": 123,
        "amount": -31240,
        "currency": "GBP",
        "category": "Shopping",
    },
    "sync_issue": {"institution": "Lloyds", "code": "reauth_required", "connection_id": 4},
    "weekly_digest": {
        "spend": 41000,
        "month_spend": 124000,
        "month_name": "November",
        "currency": "GBP",
    },
    "month_end": {
        "month": "2026-11",
        "spend": 231000,
        "currency": "GBP",
        "moved": {"saving_investing": -60000},
    },
    "pension_reminder": {"month": "2026-11", "account_id": 9},
    "subscription_new": {"amount": 999, "currency": "GBP", "period": "month"},
    "subscription_price": {"amount": 1099, "currency": "GBP", "period": "month"},
    "promo_ending": {
        "promo_ends_on": "2027-01-12",
        "days_left": 12,
        "promo_apr": Decimal("0.000"),
        "account_type": "Credit card",
    },
    "widget_refresh": {},
}


def test_format_amount_by_exponent() -> None:
    assert format_amount(31240, "GBP") == "312.40 GBP"
    assert format_amount(1500, "JPY") == "1,500 JPY"
    assert format_amount(1234, "KWD") == "1.234 KWD"
    assert format_amount(-1230, "GBP") == "-12.30 GBP"
    assert format_amount(5, "GBP") == "0.05 GBP"
    assert format_amount(123456789, "GBP") == "1,234,567.89 GBP"


@pytest.mark.parametrize(
    ("rate", "shown"),
    [
        (Decimal("0.000"), "0%"),
        (Decimal("0"), "0%"),
        (Decimal("1.900"), "1.9%"),
        (Decimal("12.500"), "12.5%"),
        (Decimal("10.000"), "10%"),
        (Decimal("2.495"), "2.495%"),
    ],
)
def test_promo_title_shows_the_real_rate(rate: Decimal, shown: str) -> None:
    promo = render("promo_ending", {**FACTS["promo_ending"], "promo_apr": rate})
    assert promo.title == f"{shown} rate ends 12 Jan"


@pytest.mark.parametrize(
    ("days", "body"), [(2, "2 days left"), (1, "1 day left"), (0, "ends today")]
)
def test_promo_days_left(days: int, body: str) -> None:
    promo = render("promo_ending", {**FACTS["promo_ending"], "days_left": days})
    assert promo.body == f"Credit card · {body}"


def test_render_matches_the_spec_table() -> None:
    assert (
        render("budget_threshold", FACTS["budget_threshold"]).title == "Eating out: 80% of budget"
    )
    budget = render("budget_threshold", FACTS["budget_threshold"])
    assert budget.body == "240.00 GBP of 300.00 GBP this month"
    assert budget.link == "spending://budgets?month=2026-11"
    large = render("large_transaction", FACTS["large_transaction"])
    assert (large.body, large.link) == ("312.40 GBP · Shopping", "spending://transactions/123")
    sync = render("sync_issue", FACTS["sync_issue"])
    assert sync.title == "Lloyds isn't syncing"
    assert "renew in BankSync" in sync.body
    weekly = render("weekly_digest", FACTS["weekly_digest"])
    assert weekly.body == "Spent 410.00 GBP; 1,240.00 GBP so far in November"
    month = render("month_end", FACTS["month_end"])
    assert (month.title, month.body) == ("November recap", "Spent 2,310.00 GBP, saved 600.00 GBP")
    assert month.link == "spending://home?month=2026-11"
    for net in (0, 60000):
        facts = {**FACTS["month_end"], "moved": {"saving_investing": net}}
        assert render("month_end", facts).body == "Spent 2,310.00 GBP"
    assert render("month_end", {**FACTS["month_end"], "moved": {}}).body == "Spent 2,310.00 GBP"
    assert render("subscription_new", FACTS["subscription_new"]).body == "9.99 GBP every month"
    promo = render("promo_ending", FACTS["promo_ending"])
    assert promo.title == "0% rate ends 12 Jan"
    assert promo.body == "Credit card · 12 days left"


def test_large_transaction_without_category() -> None:
    facts = {**FACTS["large_transaction"], "category": None}
    assert render("large_transaction", facts).body == "312.40 GBP"


def test_render_every_type() -> None:
    for type_, facts in FACTS.items():
        message = render(type_, facts)
        if type_ == "widget_refresh":
            assert message.link == ""
            continue
        assert message.title
        assert message.body
        route = message.link.removeprefix("spending://").split("?")[0].split("/")[0]
        assert route in ROUTES


def test_render_never_includes_merchant_or_description() -> None:
    for type_, facts in FACTS.items():
        message = render(type_, {**facts, **SECRETS})
        text = message.title + message.body + message.link
        assert "ZZTOPSECRET" not in text
        assert "QQHIDDEN" not in text


def test_unknown_sync_code_gets_generic_sentence() -> None:
    known = render("sync_issue", FACTS["sync_issue"]).body
    unknown = render("sync_issue", {**FACTS["sync_issue"], "code": "weird_new_code"}).body
    assert unknown and unknown != known
    assert "weird_new_code" not in unknown


def test_render_refuses_unknown_type() -> None:
    with pytest.raises(ValueError):
        render("nope", {})


def test_link_refuses_unknown_route() -> None:
    with pytest.raises(ValueError):
        link("admin")
    assert link("transactions", id=7) == "spending://transactions/7"
    assert link("budgets", month="2026-11") == "spending://budgets?month=2026-11"


def test_routes_match_shared_list() -> None:
    path = Path(__file__).resolve().parents[3] / "ios" / "deeplinks.json"
    assert set(json.loads(path.read_text())["routes"]) == ROUTES


def test_month_end_reads_saved_when_the_payload_has_it() -> None:
    # A paired move into tracked savings nets `moved` to zero; `saved` still has it (#329).
    facts = {**FACTS["month_end"], "moved": {"saving_investing": 0}, "saved": 60000}
    assert render("month_end", facts).body == "Spent 2,310.00 GBP, saved 600.00 GBP"
    # Once `saved` is there it wins, even when the old net would have shown something.
    for saved in (0, -25000):
        facts = {**FACTS["month_end"], "moved": {"saving_investing": -60000}, "saved": saved}
        assert render("month_end", facts).body == "Spent 2,310.00 GBP"
