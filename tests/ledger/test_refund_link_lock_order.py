"""An admin edit of an auto refund link and a refunds run over the same rows (#297).

Both lock the transaction rows the link joins before the link itself, so whichever comes
second waits for the first and then finishes. Neither may die in a deadlock. The race is
forced: one side pauses inside its transaction until `pg_locks` shows the other waiting.
"""

import threading
from datetime import date
from typing import Any

import pytest
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from connections.models import Account
from ledger.admin import RefundLinkAdmin
from ledger.domain.refunds import link_refunds as real_link_refunds
from ledger.models import RefundLink, Transaction
from ledger.pipeline import StageContext, StageResult
from ledger.services.refunds import link_window
from tests.factories import AccountFactory, RefundLinkFactory, TransactionFactory
from tests.ledger.test_refund_link_race import (
    _other_session,
    _run,
    _staff_client,
    _wait_until_blocked,
)

DAY = date(2026, 11, 12)


def _row(account: Account, amount: int, day: str) -> Transaction:
    return TransactionFactory.create(
        account=account,
        amount=amount,
        booked_on=day,
        merchant="Corner Grocer",
        flow_kind="spend" if amount < 0 else "refund",
        converted=True,
    )


def _linked() -> tuple[RefundLink, Transaction]:
    """A refund auto-linked to one of two purchases it could reverse. Returns the link and
    the other purchase, which the admin edit moves the link to."""
    account = AccountFactory.create()
    first = _row(account, -2500, "2026-11-10")
    second = _row(account, -2500, "2026-11-11")
    refund = _row(account, 2500, "2026-11-12")
    link = RefundLinkFactory.create(refund_txn=refund, original_txn=first, method="auto")
    return link, second


def _edit(client: Client, link: RefundLink, purchase: Transaction) -> Any:
    return client.post(
        reverse("admin:ledger_refundlink_change", args=[link.id]),
        {"refund_txn": link.refund_txn_id, "original_txn": purchase.id, "method": "auto"},
    )


def _refunds_run() -> StageResult:
    return link_window(StageContext(since=DAY, until=DAY))


def _finish(first: threading.Thread, second: threading.Thread, paused: threading.Event) -> None:
    first.start()
    assert paused.wait(10)
    second.start()
    first.join(30)
    second.join(30)
    assert not first.is_alive() and not second.is_alive()


@pytest.mark.django_db(transaction=True)
def test_a_refunds_run_waits_for_an_admin_edit_of_its_link(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    link, other = _linked()
    client = _staff_client()
    watcher = _other_session()
    saved = threading.Event()
    blocked: list[bool] = []
    real_save = RefundLinkAdmin.save_model

    def save_model(self: RefundLinkAdmin, *args: Any) -> None:
        # The link is written but not committed. Hold it there until the run waits.
        real_save(self, *args)
        saved.set()
        blocked.append(_wait_until_blocked(watcher))

    monkeypatch.setattr(RefundLinkAdmin, "save_model", save_model)
    outcomes: dict[str, object] = {}
    editing = _run("admin", lambda: _edit(client, link, other), outcomes)
    running = _run("refunds", _refunds_run, outcomes)

    _finish(editing, running, saved)
    watcher.close()

    assert blocked == [True], "the refunds run never waited for the admin edit"
    assert getattr(outcomes["admin"], "status_code", None) == 302, outcomes
    assert isinstance(outcomes["refunds"], StageResult), outcomes
    assert RefundLink.objects.filter(refund_txn_id=link.refund_txn_id).count() == 1


@pytest.mark.django_db(transaction=True)
def test_an_admin_edit_waits_for_a_refunds_run_holding_its_link(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    link, other = _linked()
    client = _staff_client()
    watcher = _other_session()
    locked = threading.Event()
    blocked: list[bool] = []

    def link_refunds(*args: Any) -> Any:
        # The run holds its rows and its auto links now. Hold them until the admin waits.
        if threading.current_thread().name == "refunds":
            locked.set()
            blocked.append(_wait_until_blocked(watcher))
        return real_link_refunds(*args)

    monkeypatch.setattr("ledger.services.refunds.link_refunds", link_refunds)
    outcomes: dict[str, object] = {}
    running = _run("refunds", _refunds_run, outcomes)
    editing = _run("admin", lambda: _edit(client, link, other), outcomes)

    _finish(running, editing, locked)
    watcher.close()

    assert blocked == [True], "the admin edit never waited for the refunds run"
    assert isinstance(outcomes["refunds"], StageResult), outcomes
    assert getattr(outcomes["admin"], "status_code", None) == 302, outcomes
    # The edit came last, so Eddie's choice of purchase is what stands.
    assert RefundLink.objects.get(id=link.id).original_txn_id == other.id


@pytest.mark.django_db
def test_an_admin_edit_locks_the_links_rows_before_the_link() -> None:
    # The order a refunds run takes them in, so neither can hold one while waiting for the
    # other (docs/architecture.md section 5).
    link, other = _linked()
    client = _staff_client()

    with CaptureQueriesContext(connection) as ctx:
        response = _edit(client, link, other)

    assert response.status_code == 302
    locks = [q["sql"] for q in ctx.captured_queries if "FOR UPDATE" in q["sql"]]
    tables = [
        "link" if 'FROM "ledger_refundlink"' in sql else "rows"
        for sql in locks
        if 'FROM "ledger_refundlink"' in sql or 'FROM "ledger_transaction"' in sql
    ]
    assert tables == ["rows", "link"], locks
