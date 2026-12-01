import datetime as dt
from decimal import Decimal

import pytest
from django.core.exceptions import ValidationError
from django.utils import timezone
from pytest_django.fixtures import DjangoAssertNumQueries

from connections.models import Account
from insights.domain import debt
from insights.domain.debt import Terms
from insights.models import DebtTerms
from insights.selectors import debts
from insights.services.alerts import queue_promo_warnings
from insights.stages import PromoWarningsTask
from ledger.pipeline import StageContext
from notify.models import Notification
from ops.stages import DAILY_TASKS
from tests.factories import (
    AccountFactory,
    BalanceSnapshotFactory,
    DebtTermsFactory,
    FxRateFactory,
)

pytestmark = pytest.mark.django_db

TODAY = dt.date(2026, 11, 29)
MONTH_ENDS = [
    dt.date(2026, 7, 31),
    dt.date(2026, 8, 31),
    dt.date(2026, 9, 30),
    dt.date(2026, 10, 31),
]


def _account(
    name: str = "Synthetic Card", type_: str = "card", currency: str = "GBP", active: bool = True
) -> Account:
    return AccountFactory.create(
        name=name,
        type=type_,
        currency=currency,
        is_active=active,
    )


def _snap(account: Account, as_of: dt.date, amount: int) -> None:
    BalanceSnapshotFactory.create(account=account, as_of=as_of, amount=amount)


def _terms(account: Account, **kw: object) -> DebtTerms:
    return DebtTermsFactory.create(account=account, **kw)


def test_debt_line_for_card_with_terms() -> None:
    card = _account()
    for as_of, amount in zip(MONTH_ENDS, [-300000, -270000, -240000, -210000], strict=True):
        _snap(card, as_of, amount)
    _terms(card, apr=Decimal("24.900"), min_payment=2500)
    terms = Terms(Decimal("24.900"), None, None, 2500)

    [line] = debts(TODAY)

    assert line.owed == 210000
    assert line.monthly_payment == 30000
    assert line.terms == terms
    assert line.projection == debt.project(210000, terms, 30000, today=TODAY)
    assert line.promo_warning is False


def test_terms_currency_must_match() -> None:
    card = _account(currency="GBP")
    with pytest.raises(ValidationError) as exc:
        DebtTerms(account=card, currency="EUR").full_clean()
    assert "currency" in exc.value.message_dict


def test_terms_refused_on_non_debt_account() -> None:
    current = _account(name="Synthetic Current", type_="current")
    with pytest.raises(ValidationError) as exc:
        DebtTerms(account=current, currency="GBP").full_clean()
    assert "account" in exc.value.message_dict


@pytest.mark.parametrize(
    ("kw", "missing"),
    [
        ({"promo_apr": Decimal(0)}, "promo_ends_on"),
        ({"promo_ends_on": dt.date(2027, 1, 20)}, "promo_apr"),
    ],
)
def test_promo_rate_and_end_date_come_together(kw: dict[str, object], missing: str) -> None:
    card = _account()
    with pytest.raises(ValidationError) as exc:
        DebtTerms(account=card, currency="GBP", **kw).full_clean()
    assert missing in exc.value.message_dict


def test_terms_accepted_on_loan() -> None:
    loan = _account(name="Synthetic Loan", type_="loan")
    DebtTerms(account=loan, currency="GBP").full_clean()


def test_card_without_history_uses_min_payment() -> None:
    card = _account()
    _snap(card, dt.date(2026, 11, 20), -50000)
    _terms(card, apr=Decimal("20.000"), min_payment=4000)

    [line] = debts(TODAY)

    assert line.owed == 50000
    assert line.monthly_payment == 4000


def test_non_falling_balance_has_no_payment() -> None:
    card = _account()
    for as_of, amount in zip(MONTH_ENDS, [-100000, -110000, -120000, -130000], strict=True):
        _snap(card, as_of, amount)
    _terms(card, apr=Decimal("20.000"), min_payment=4000)

    [line] = debts(TODAY)

    assert line.monthly_payment is None
    assert line.projection is not None
    assert line.projection.payoff_on is None


def test_card_without_terms_has_no_projection() -> None:
    card = _account()
    for as_of, amount in zip(MONTH_ENDS, [-300000, -270000, -240000, -210000], strict=True):
        _snap(card, as_of, amount)

    [line] = debts(TODAY)

    assert line.terms is None
    assert line.projection is None
    assert line.promo_warning is False
    assert line.monthly_payment == 30000


def test_future_snapshot_does_not_change_owed() -> None:
    card = _account()
    _snap(card, dt.date(2026, 11, 1), -1000)
    _snap(card, dt.date(2026, 12, 31), -9000)

    [line] = debts(TODAY)

    assert line.owed == 1000


def test_debts_query_count(django_assert_num_queries: DjangoAssertNumQueries) -> None:
    for n in range(3):
        card = _account(name=f"Card {n}")
        for as_of in MONTH_ENDS:
            _snap(card, as_of, -1000)
        _terms(card, apr=Decimal("20.000"), min_payment=100)

    with django_assert_num_queries(2):
        assert len(debts(TODAY)) == 3


def test_inactive_and_snapshotless_and_other_accounts_left_out() -> None:
    shown = _account(name="Shown")
    _snap(shown, dt.date(2026, 11, 1), -1000)
    _snap(_account(name="Closed", active=False), dt.date(2026, 11, 1), -1000)
    _account(name="Empty")
    _snap(_account(name="Current", type_="current"), dt.date(2026, 11, 1), 1000)

    assert [line.name for line in debts(TODAY)] == ["Shown"]


def test_account_ids_filter_and_ordering() -> None:
    b = _account(name="B card")
    a = _account(name="A card")
    for acct in (a, b):
        _snap(acct, dt.date(2026, 11, 1), -1000)

    assert [line.name for line in debts(TODAY)] == ["A card", "B card"]
    assert [line.name for line in debts(TODAY, account_ids=[b.id])] == ["B card"]


def test_promo_warning_flag_on_line() -> None:
    card = _account()
    _snap(card, dt.date(2026, 11, 1), -1000)
    _terms(card, apr=Decimal("20.000"), promo_apr=Decimal(0), promo_ends_on=dt.date(2027, 1, 20))

    [line] = debts(TODAY)

    assert line.promo_warning is True


def _promo_card(ends: dt.date) -> Account:
    card = _account()
    _terms(card, apr=Decimal("20.000"), promo_apr=Decimal(0), promo_ends_on=ends)
    return card


def test_promo_warning_not_queued_at_61_days() -> None:
    _promo_card(TODAY + dt.timedelta(days=61))

    assert queue_promo_warnings(TODAY) == 0
    assert Notification.objects.count() == 0


def test_promo_warning_queued_at_60_days() -> None:
    card = _promo_card(TODAY + dt.timedelta(days=60))

    assert queue_promo_warnings(TODAY) == 1
    note = Notification.objects.get()
    assert note.type == Notification.Type.PROMO_ENDING
    assert note.payload == {"account_id": card.id, "promo_ends_on": "2027-01-28", "days_left": 60}


def test_promo_warning_queued_once() -> None:
    card = _promo_card(dt.date(2026, 12, 20))

    assert queue_promo_warnings(TODAY) == 1
    assert queue_promo_warnings(TODAY + dt.timedelta(days=1)) == 0
    assert Notification.objects.get().dedupe_key == f"promo:{card.id}:2026-12-20"


def test_promo_warning_skips_inactive_account() -> None:
    card = _promo_card(dt.date(2026, 12, 20))
    Account.objects.filter(pk=card.pk).update(is_active=False)

    assert queue_promo_warnings(TODAY) == 0


def _skipped_at_send(card: Account, ends: dt.date, code: str, *, age_days: int = 3) -> Notification:
    """The row for `ends`, as the push run left it after skipping it `age_days` ago."""
    note = Notification.objects.get(dedupe_key=f"promo:{card.id}:{ends.isoformat()}")
    Notification.objects.filter(pk=note.pk).update(
        status=Notification.Status.SKIPPED,
        last_error=code,
        attempts=1,
        claimed_at=timezone.now() - dt.timedelta(days=age_days),
        created_at=timezone.now() - dt.timedelta(days=age_days),
    )
    return note


@pytest.mark.parametrize("code", ["promo_changed", "promo_unknown", "account_gone"])
def test_promo_warning_skipped_as_stale_is_queued_again_when_terms_match(code: str) -> None:
    ends = dt.date(2026, 12, 20)
    card = _promo_card(ends)
    assert queue_promo_warnings(TODAY) == 1
    note = _skipped_at_send(card, ends, code)

    assert queue_promo_warnings(TODAY + dt.timedelta(days=2)) == 1

    note.refresh_from_db()
    assert (note.status, note.last_error, note.attempts, note.claimed_at) == (
        Notification.Status.PENDING,
        "",
        0,
        None,
    )
    assert note.payload == {"account_id": card.id, "promo_ends_on": "2026-12-20", "days_left": 19}
    # A row created days ago would be aged out as stale by the next claim before it went.
    assert note.created_at > timezone.now() - dt.timedelta(minutes=1)
    assert Notification.objects.count() == 1


@pytest.mark.parametrize(
    ("status", "code"),
    [
        (Notification.Status.SENT, ""),
        (Notification.Status.FAILED, "unknown"),
        (Notification.Status.SKIPPED, "stale"),
        (Notification.Status.SKIPPED, "promo_ended"),
        (Notification.Status.SKIPPED, "no_device"),
        (Notification.Status.PENDING, "out_of_time"),
    ],
)
def test_promo_warning_with_another_outcome_is_left_alone(status: str, code: str) -> None:
    ends = dt.date(2026, 12, 20)
    card = _promo_card(ends)
    assert queue_promo_warnings(TODAY) == 1
    note = _skipped_at_send(card, ends, code)
    Notification.objects.filter(pk=note.pk).update(status=status)
    before = Notification.objects.filter(pk=note.pk).values().get()

    assert queue_promo_warnings(TODAY + dt.timedelta(days=2)) == 0

    assert Notification.objects.filter(pk=note.pk).values().get() == before


def test_promo_warning_skipped_as_stale_stays_skipped_while_terms_differ() -> None:
    ends = dt.date(2026, 12, 20)
    card = _promo_card(ends)
    assert queue_promo_warnings(TODAY) == 1
    note = _skipped_at_send(card, ends, "promo_changed")
    DebtTerms.objects.filter(account=card).update(promo_ends_on=dt.date(2027, 1, 5))

    assert queue_promo_warnings(TODAY + dt.timedelta(days=1)) == 1  # the new date's row

    note.refresh_from_db()
    assert (note.status, note.last_error) == (Notification.Status.SKIPPED, "promo_changed")


def test_promo_warning_without_a_rate_is_not_queued_again_until_one_is_set() -> None:
    # The push run skips it as promo_unknown; queueing it again each sync would only flap.
    ends = dt.date(2026, 12, 20)
    card = _promo_card(ends)
    assert queue_promo_warnings(TODAY) == 1
    note = _skipped_at_send(card, ends, "promo_unknown")
    DebtTerms.objects.filter(account=card).update(promo_apr=None)

    assert queue_promo_warnings(TODAY + dt.timedelta(days=1)) == 0
    note.refresh_from_db()
    assert (note.status, note.last_error) == (Notification.Status.SKIPPED, "promo_unknown")

    DebtTerms.objects.filter(account=card).update(promo_apr=Decimal("0"))
    assert queue_promo_warnings(TODAY + dt.timedelta(days=2)) == 1


def test_promo_task_honours_connection_ids(monkeypatch: pytest.MonkeyPatch) -> None:
    mine = _promo_card(dt.date(2026, 12, 20))
    other = _account(name="Other card")
    _terms(other, promo_apr=Decimal("0"), promo_ends_on=dt.date(2026, 12, 21))
    monkeypatch.setattr("insights.stages.timezone.localdate", lambda: TODAY)

    result = PromoWarningsTask().run(StageContext(connection_ids=(mine.connection_id,)))

    assert result.counts == {"warnings_queued": 1}
    assert Notification.objects.get().payload["account_id"] == mine.id
    assert PromoWarningsTask().run(StageContext()).counts == {"warnings_queued": 1}


def test_daily_order_has_promo_warnings_after_subscriptions() -> None:
    names = [t.name for t in DAILY_TASKS]
    assert names.index("promo_warnings") == names.index("subscriptions") + 1


# --- reporting-currency amounts ---------------------------------------------------------


def _eur_rate(rate: str, day: dt.date = dt.date(2026, 11, 27)) -> None:
    FxRateFactory.create(date=day, currency="EUR", rate=Decimal(rate))


def _card_in(currency: str) -> Account:
    card = _account(name=f"{currency} Card", currency=currency)
    for as_of, amount in zip(MONTH_ENDS, [-300001, -270001, -240001, -210001], strict=True):
        _snap(card, as_of, amount)
    _terms(
        card,
        apr=Decimal("24.900"),
        promo_apr=Decimal("0.000"),
        promo_ends_on=dt.date(2027, 3, 1),
        min_payment=2501,
    )
    return card


def test_debt_in_the_reporting_currency_needs_no_rate() -> None:
    _card_in("GBP")

    [line] = debts(TODAY)

    assert line.reporting_currency == "GBP"
    assert line.owed_reporting == line.owed
    assert line.monthly_payment_reporting == line.monthly_payment
    assert line.min_payment_reporting == 2501
    assert line.projection is not None
    assert line.balance_at_promo_end_reporting == line.projection.balance_at_promo_end
    assert line.total_interest_reporting == line.projection.total_interest
    assert line.unconverted == 0


def test_foreign_debt_converts_each_amount_once_at_the_current_rate() -> None:
    from ledger.domain.fx import to_reporting

    _eur_rate("0.80", dt.date(2026, 11, 20))
    _eur_rate("0.85")
    _card_in("EUR")

    [line] = debts(TODAY)

    assert (line.owed, line.currency) == (210001, "EUR")
    # 2100.01 EUR at 0.85 is 178500.85 pence: rounded once, to 178501.
    assert line.owed_reporting == 178501
    # 25.01 EUR at 0.85 is 2125.85 pence, so 2126.
    assert line.min_payment_reporting == 2126
    assert line.monthly_payment == 30000
    assert line.monthly_payment_reporting == 25500
    projection = line.projection
    assert projection is not None and projection.balance_at_promo_end is not None
    rates = {"EUR": Decimal("0.85")}
    # Each projection amount is the original converted, not a projection run in pounds.
    assert line.balance_at_promo_end_reporting == to_reporting(
        projection.balance_at_promo_end, "EUR", rates, "GBP"
    )
    assert line.total_interest_reporting == to_reporting(
        projection.total_interest, "EUR", rates, "GBP"
    )
    assert line.unconverted == 0


def test_foreign_debt_without_a_rate_counts_what_it_left_out() -> None:
    _eur_rate("0.85", dt.date(2026, 11, 21))  # eight days before TODAY: too old
    _card_in("EUR")
    bare = _account(name="Bare EUR Loan", type_="loan", currency="EUR")
    _snap(bare, MONTH_ENDS[-1], -5000)

    lines = {line.name: line for line in debts(TODAY)}

    card = lines["EUR Card"]
    assert card.owed_reporting is None
    assert card.monthly_payment_reporting is None
    assert card.min_payment_reporting is None
    assert card.balance_at_promo_end_reporting is None
    assert card.total_interest_reporting is None
    assert card.unconverted == 5
    # A loan with no terms has only what is owed (its payment is unknown, not unconverted).
    loan = lines["Bare EUR Loan"]
    assert loan.monthly_payment is None
    assert (loan.owed_reporting, loan.unconverted) == (None, 1)


def test_foreign_debts_add_one_query_for_rates(
    django_assert_num_queries: DjangoAssertNumQueries,
) -> None:
    _eur_rate("0.85")
    for n in range(3):
        card = _account(name=f"Card {n}", currency="EUR")
        for as_of in MONTH_ENDS:
            _snap(card, as_of, -1000)
        _terms(card, apr=Decimal("20.000"), min_payment=100)

    with django_assert_num_queries(3):
        assert len(debts(TODAY)) == 3
