"""Auto refund links left on older transfer pairs are cleared (#301).

Before #299 the transfers stage paired legs without dropping their auto refund links, so
an older pair can still carry them. The stage now clears them on the pairs it keeps in
its window, and `clear_pair_refund_links` does the same across all history. Both drop
only auto links: a hand link, or a category Eddie set, is his call.
"""

import io
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date, timedelta
from typing import Any

import pytest
from django.core.management import CommandError, call_command
from django.db import connection
from django.test.utils import CaptureQueriesContext

from connections.models import Account
from ledger.domain.accounts import as_account_type
from ledger.domain.totals import TotalRow, totals
from ledger.models import Category, RefundLink, Transaction, TransferPair
from ledger.pipeline import StageContext
from ledger.services import legs as legs_module
from ledger.services.refunds import link_window
from ledger.services.transfers import match_window
from tests.factories import AccountFactory, RefundLinkFactory, TransactionFactory

pytestmark = pytest.mark.django_db

DAY = date(2026, 11, 10)
# Far enough from DAY that the matcher never takes these rows for transfer legs.
LONG_AGO = DAY - timedelta(days=30)
LATER = DAY + timedelta(days=20)
MERCHANT = "Corner Grocer"


def _txn(account: Account, amount: int, booked_on: date = DAY, **kw: Any) -> Transaction:
    fields: dict[str, Any] = {
        "booked_on": booked_on,
        "merchant": MERCHANT,
        "flow_kind": "spend" if amount < 0 else "income",
        "converted": True,
    }
    fields.update(kw)
    return TransactionFactory.create(account=account, amount=amount, **fields)


def _fresh(row: Transaction) -> Transaction:
    return Transaction.objects.get(id=row.id)


def _groceries() -> Category:
    return Category.objects.get_or_create(name="Groceries")[0]


class Stale:
    """A pair as the stage left it before #299: an auto link on each leg.

    The credit leg is linked as the refund of an older purchase, using up its refund room,
    and the debit leg has a later refund linked to it, which nets the spend down by 12.00.
    """

    def __init__(self, *, pair_method: str = "auto", link_method: str = "auto") -> None:
        home, away = AccountFactory.create(), AccountFactory.create()
        groceries = _groceries()
        self.purchase = _txn(home, -7000, LONG_AGO, category=groceries, category_source="rule")
        self.credit = _txn(
            home, 5000, flow_kind="transfer", category=groceries, category_source="refund"
        )
        self.debit = _txn(away, -5000, flow_kind="transfer", merchant="Transfer")
        self.refund = _txn(
            away, 1200, LATER, flow_kind="refund", category=groceries, category_source="refund"
        )
        self.pair = TransferPair.objects.create(
            out_txn=self.debit, in_txn=self.credit, method=pair_method, confidence=1
        )
        self.credit_link = RefundLinkFactory.create(
            refund_txn=self.credit, original_txn=self.purchase, method="auto"
        )
        self.debit_link = RefundLinkFactory.create(
            refund_txn=self.refund, original_txn=self.debit, method=link_method
        )

    def rows(self) -> list[Transaction]:
        return [_fresh(r) for r in (self.purchase, self.credit, self.debit, self.refund)]


def _spend(rows: list[Transaction]) -> int:
    return totals(
        (
            TotalRow(
                r.amount_reporting,
                r.reporting_currency,
                r.amount,
                r.flow_kind,
                r.status,
                False,
                account_type=as_account_type(r.account.type),
            )
            for r in rows
        ),
        currency="GBP",
    ).spend


def _state() -> tuple[list[tuple[Any, ...]], list[tuple[Any, ...]], list[tuple[Any, ...]]]:
    """Every row, link and pair, as the totals and the refunds stage see them."""
    rows = Transaction.objects.order_by("id").values_list(
        "id", "flow_kind", "category_id", "category_source", "review_reason", "updated_at"
    )
    links = RefundLink.objects.order_by("id").values_list("id", "refund_txn_id", "original_txn_id")
    pairs = TransferPair.objects.order_by("id").values_list("id", "out_txn_id", "in_txn_id")
    return list(rows), list(links), list(pairs)


def _run(day: date = DAY) -> Any:
    return match_window(StageContext(since=day, until=day))


def _assert_cleared(stale: Stale) -> None:
    """Both auto links are gone with the categories they copied, and spend is whole again."""
    assert not RefundLink.objects.filter(id__in=[stale.credit_link.id, stale.debit_link.id])
    purchase, credit, debit, refund = stale.rows()
    assert (credit.flow_kind, debit.flow_kind) == ("transfer", "transfer")
    assert (credit.category_id, credit.category_source) == (None, "")
    assert (refund.category_id, refund.category_source) == (None, "")
    assert refund.flow_kind == "income"
    # The purchase keeps the category it had; nothing nets it or the debit down now.
    assert (purchase.category_id, purchase.category_source) == (_groceries().id, "rule")
    assert _spend(stale.rows()) == 7000


# --- the transfers stage -------------------------------------------------------------------


def test_the_stage_clears_auto_links_on_an_older_auto_pair_it_keeps() -> None:
    stale = Stale()
    # The later refund nets the debit, which is a transfer, down: spend reads 58.00.
    assert _spend(stale.rows()) == 5800

    result = _run()

    assert result.counts["pairs_kept"] == 1
    assert result.counts["pairs_created"] == 0
    assert TransferPair.objects.filter(id=stale.pair.id).exists()
    _assert_cleared(stale)
    # A refund booked later, in a run that misses the pair, finds the purchase's room free.
    later = _txn(stale.purchase.account, 7000, DAY + timedelta(days=40))
    link_window(StageContext(since=later.booked_on, until=later.booked_on))
    assert RefundLink.objects.get(refund_txn=later).original_txn_id == stale.purchase.id


def test_a_second_stage_run_changes_nothing() -> None:
    Stale()
    _run()
    before = _state()

    result = _run()

    assert result.counts["pairs_kept"] == 1
    assert _state() == before


def test_the_stage_leaves_a_pair_its_window_does_not_reach() -> None:
    stale = Stale()

    _run(DAY + timedelta(days=60))

    assert RefundLink.objects.count() == 2
    assert _spend(stale.rows()) == 5800


def test_a_category_eddie_set_on_the_freed_refund_stays() -> None:
    stale = Stale()
    eddie = Category.objects.create(name="Gifts", is_spend=True)
    Transaction.objects.filter(id=stale.refund.id).update(category=eddie, category_source="manual")

    _run()

    assert not RefundLink.objects.exists()
    refund = _fresh(stale.refund)
    assert (refund.category_id, refund.category_source) == (eddie.id, "manual")


def test_a_hand_link_on_a_kept_pairs_leg_survives_the_stage() -> None:
    stale = Stale(link_method="manual")

    result = _run()

    # As before #301: a leg Eddie linked by hand is his call, so the auto pair goes.
    assert result.counts["pairs_removed"] == 1
    assert RefundLink.objects.filter(id=stale.debit_link.id, method="manual").exists()
    refund = _fresh(stale.refund)
    assert (refund.category_id, refund.category_source) == (_groceries().id, "refund")


def test_the_kept_legs_and_their_links_rows_are_locked_together_debits_first() -> None:
    stale = Stale()

    with CaptureQueriesContext(connection) as ctx:
        _run()

    locks = [q["sql"] for q in ctx.captured_queries if "FOR UPDATE" in q["sql"]]
    debits_first = 'ORDER BY "ledger_transaction"."amount" >= 0 ASC, "ledger_transaction"."id" ASC'
    assert locks, "the stage locked nothing"
    assert debits_first in locks[0], locks
    with connection.cursor() as cursor:
        cursor.execute(locks[0].replace(" FOR UPDATE", "").replace("%", "%%"))
        got = {r[0] for r in cursor.fetchall()}
    assert got == {stale.purchase.id, stale.credit.id, stale.debit.id, stale.refund.id}


def test_a_pair_eddie_removes_after_the_read_keeps_its_links(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Eddie unpairs the legs between the stage's read and its lock: they are no transfer
    now, so their links are for the refunds stage to judge."""
    stale = Stale()
    real = legs_module.hold_legs

    def hold_legs(ids: Any, **kw: Any) -> Any:
        TransferPair.objects.filter(id=stale.pair.id).delete()
        return real(ids, **kw)

    monkeypatch.setattr("ledger.services.transfers.legs.hold_legs", hold_legs)

    _run()

    assert RefundLink.objects.count() == 2


def test_a_leg_locked_after_the_read_keeps_its_links(monkeypatch: pytest.MonkeyPatch) -> None:
    """Eddie locks a leg's kind between the stage's read and its lock: that leg is his."""
    stale = Stale()
    real = legs_module.hold_legs

    def hold_legs(ids: Any, **kw: Any) -> Any:
        Transaction.objects.filter(id=stale.debit.id).update(flow_kind_locked=True)
        return real(ids, **kw)

    monkeypatch.setattr("ledger.services.transfers.legs.hold_legs", hold_legs)

    _run()

    assert RefundLink.objects.filter(id=stale.debit_link.id).exists()
    assert not RefundLink.objects.filter(id=stale.credit_link.id).exists()


# --- the management command ----------------------------------------------------------------


def _command() -> list[str]:
    out = io.StringIO()
    call_command("clear_pair_refund_links", stdout=out)
    return out.getvalue().splitlines()


@pytest.mark.parametrize("pair_method", ["auto", "manual"])
def test_the_command_clears_pairs_outside_any_window(pair_method: str) -> None:
    stale = Stale(pair_method=pair_method)

    lines = _command()

    assert lines == ["pairs=1 links_removed=2 skipped=0"]
    assert TransferPair.objects.filter(id=stale.pair.id).exists()
    _assert_cleared(stale)


def test_a_second_command_run_has_nothing_to_do() -> None:
    Stale()
    _command()
    before = _state()

    lines = _command()

    assert lines == ["pairs=0 links_removed=0 skipped=0", "nothing to clear"]
    assert _state() == before


def test_the_command_prints_counts_only() -> None:
    Stale()

    out = "\n".join(_command())

    assert MERCHANT not in out
    assert "Transfer" not in out
    assert "5000" not in out and "50.00" not in out


def test_the_command_leaves_a_pair_with_a_hand_link_alone() -> None:
    stale = Stale(link_method="manual")
    before = _state()

    lines = _command()

    assert lines[0] == "pairs=0 links_removed=0 skipped=1"
    assert _state() == before
    assert RefundLink.objects.filter(id=stale.debit_link.id, method="manual").exists()


def test_the_command_leaves_a_locked_leg_alone() -> None:
    stale = Stale()
    Transaction.objects.filter(id=stale.debit.id).update(flow_kind_locked=True)

    lines = _command()

    assert lines == ["pairs=1 links_removed=1 skipped=1"]
    assert RefundLink.objects.filter(id=stale.debit_link.id).exists()
    assert not RefundLink.objects.filter(id=stale.credit_link.id).exists()


def test_the_command_leaves_unpaired_rows_alone() -> None:
    stale = Stale()
    TransferPair.objects.all().delete()
    before = _state()

    lines = _command()

    assert lines[0] == "pairs=0 links_removed=0 skipped=0"
    assert _state() == before
    assert RefundLink.objects.count() == 2
    assert _fresh(stale.refund).category_source == "refund"


def test_the_command_refuses_while_a_sync_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    Stale()

    @contextmanager
    def held(name: str, **kw: Any) -> Iterator[bool]:
        yield False

    monkeypatch.setattr("ledger.services.transfers.job_lock", held)

    with pytest.raises(CommandError, match=r"^a sync holds the sync lock"):
        _command()
    assert RefundLink.objects.count() == 2
