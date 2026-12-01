"""The transfer-pair admin against edits and syncs that land while it works (#315).

Each test makes the other writer act at the one moment that matters, through a second
database session or a second thread, so the race happens every run rather than once a
month. A pair's legs decide whether a row counts as spend, so none of these may leave a
leg marked as a transfer with no pair, or undo an edit nobody saw.
"""

import threading
import time
from datetime import date
from typing import Any

import pytest
from django.db import connection
from django.http import HttpResponse
from django.test import Client
from django.urls import reverse

from connections.models import Account
from ledger.models import Transaction, TransferPair
from ledger.pipeline import StageContext
from ledger.services import legs
from ledger.services.transfers import match_window
from tests.factories import AccountFactory, TransactionFactory
from tests.ledger.test_refund_link_race import (
    _WAITING,
    _other_session,
    _run,
    _staff_client,
    _wait_until_blocked,
)

NOVEMBER = StageContext(since=date(2026, 11, 1), until=date(2026, 11, 30))


def _row(account: Account, amount: int, **kw: Any) -> Transaction:
    fields: dict[str, Any] = {
        "booked_on": "2026-11-12",
        "merchant": "Transfer",
        "flow_kind": "spend" if amount < 0 else "income",
        "converted": True,
    }
    fields.update(kw)
    return TransactionFactory.create(account=account, amount=amount, **fields)


def _leg(amount: int) -> Transaction:
    return _row(AccountFactory.create(), amount)


def _pair(out: Transaction, into: Transaction, method: str = "manual") -> TransferPair:
    """A pair whose legs already carry the transfer kind, as pairing leaves them."""
    pair = TransferPair.objects.create(out_txn=out, in_txn=into, method=method, confidence=1)
    Transaction.objects.filter(id__in=[out.id, into.id]).update(flow_kind="transfer")
    return pair


def _kinds(*rows: Transaction) -> list[str]:
    return [Transaction.objects.get(id=r.id).flow_kind for r in rows]


def _before_the_lock(monkeypatch: pytest.MonkeyPatch, act: Any, times: int = 1) -> None:
    """Run `act(session, n)`, committed from another session, just before the legs are
    locked, for each of the first `times` locks."""
    real = legs.hold_legs
    done: list[bool] = []

    def hold_legs(*args: Any, **kwargs: Any) -> dict[int, Transaction]:
        if len(done) < times:
            other = _other_session()
            try:
                act(other, len(done))
            finally:
                other.close()
            done.append(True)
        return real(*args, **kwargs)

    monkeypatch.setattr(legs, "hold_legs", hold_legs)


def _move(other: Any, pair: TransferPair, was: Transaction, to: Transaction) -> None:
    """Move the pair's incoming leg from `was` to `to`, as an admin edit does."""
    other.execute("update ledger_transferpair set in_txn_id = %s where id = %s", (to.id, pair.id))
    other.execute("update ledger_transaction set flow_kind = 'transfer' where id = %s", (to.id,))
    other.execute("update ledger_transaction set flow_kind = 'income' where id = %s", (was.id,))


@pytest.mark.django_db(transaction=True)
def test_deleting_a_pair_whose_legs_moved_after_the_read_releases_the_legs_it_has_now(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    out, into, spare = _leg(-2500), _leg(2500), _leg(2500)
    pair = _pair(out, into)

    # Another admin edit commits between the delete's read and its lock: the pair now
    # joins `out` and `spare`, and `into` is no transfer.
    _before_the_lock(monkeypatch, lambda other, _: _move(other, pair, into, spare))

    response = _staff_client().post(
        reverse("admin:ledger_transferpair_delete", args=[pair.id]), {"post": "yes"}
    )

    assert response.status_code == 302, response.content
    assert not TransferPair.objects.exists()
    assert not Transaction.objects.filter(flow_kind="transfer").exists()
    assert _kinds(out, into, spare) == ["spend", "income", "income"]


@pytest.mark.django_db(transaction=True)
def test_deleting_a_pair_whose_legs_keep_moving_still_releases_the_last_ones(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # An edit lands before every lock the delete tries, so it ends up holding the newest
    # leg late rather than reading again.
    out, into = _leg(-2500), _leg(2500)
    spares = [_leg(2500) for _ in range(legs.RELEASE_TRIES)]
    pair = _pair(out, into)
    chain = [into, *spares]
    _before_the_lock(
        monkeypatch,
        lambda other, n: _move(other, pair, chain[n], chain[n + 1]),
        times=legs.RELEASE_TRIES,
    )

    response = _staff_client().post(
        reverse("admin:ledger_transferpair_delete", args=[pair.id]), {"post": "yes"}
    )

    assert response.status_code == 302, response.content
    assert not TransferPair.objects.exists()
    assert not Transaction.objects.filter(flow_kind="transfer").exists()
    assert _kinds(out, *chain) == ["spend", *["income"] * len(chain)]


def _edit(client: Client, pair: TransferPair, shown: tuple[int, int], new: tuple[int, int]) -> Any:
    """Post the change form as a browser does, with the legs it showed when it opened."""
    return client.post(
        reverse("admin:ledger_transferpair_change", args=[pair.id]),
        {
            "out_txn": new[0],
            "in_txn": new[1],
            "confidence": "1",
            "method": "manual",
            "initial-out_txn": shown[0],
            "initial-in_txn": shown[1],
            "initial-confidence": "1",
            "initial-method": "manual",
        },
    )


@pytest.mark.django_db
def test_saving_the_pair_form_after_another_edit_moved_its_legs_is_refused() -> None:
    out, into, theirs, mine = _leg(-2500), _leg(2500), _leg(2500), _leg(2500)
    pair = _pair(out, into)
    # The form opened on (out, into). Then another edit moved the pair to (out, theirs).
    TransferPair.objects.filter(id=pair.id).update(in_txn=theirs)
    Transaction.objects.filter(id=theirs.id).update(flow_kind="transfer")
    Transaction.objects.filter(id=into.id).update(flow_kind="income")

    response = _edit(_staff_client(), pair, shown=(out.id, into.id), new=(out.id, mine.id))

    assert response.status_code == 200, response
    errors = response.context["adminform"].form.non_field_errors()
    assert "This pair changed while you were editing. Reload and try again." in errors
    got = TransferPair.objects.get(id=pair.id)
    assert (got.out_txn_id, got.in_txn_id) == (out.id, theirs.id)
    assert _kinds(out, into, theirs, mine) == ["transfer", "income", "transfer", "income"]


@pytest.mark.django_db
def test_saving_the_pair_form_when_its_legs_are_as_shown_still_works() -> None:
    out, into, spare = _leg(-2500), _leg(2500), _leg(2500)
    pair = _pair(out, into)

    response = _edit(_staff_client(), pair, shown=(out.id, into.id), new=(out.id, spare.id))

    assert response.status_code == 302, response.content
    got = TransferPair.objects.get(id=pair.id)
    assert (got.out_txn_id, got.in_txn_id) == (out.id, spare.id)
    assert _kinds(out, into, spare) == ["transfer", "income", "transfer"]


@pytest.mark.django_db
def test_saving_the_pair_form_after_the_pair_was_deleted_is_refused() -> None:
    out, into = _leg(-2500), _leg(2500)
    pair = _pair(out, into)
    client = _staff_client()
    form_page = client.get(reverse("admin:ledger_transferpair_change", args=[pair.id]))
    assert form_page.status_code == 200
    # The admin loads the pair for the post, then a delete commits before the form locks it.
    real = legs.hold_legs

    def hold_legs(*args: Any, **kwargs: Any) -> dict[int, Transaction]:
        TransferPair.objects.filter(id=pair.id).delete()
        return real(*args, **kwargs)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(legs, "hold_legs", hold_legs)
        response = _edit(client, pair, shown=(out.id, into.id), new=(out.id, into.id))

    assert response.status_code == 200, response
    errors = response.context["adminform"].form.non_field_errors()
    assert "This pair changed while you were editing. Reload and try again." in errors
    assert not TransferPair.objects.exists()


@pytest.mark.django_db(transaction=True)
def test_the_pair_form_refuses_a_leg_deleted_after_it_opened(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    out, into = _leg(-2500), _leg(2500)

    _before_the_lock(
        monkeypatch,
        lambda other, _: other.execute("delete from ledger_transaction where id = %s", (into.id,)),
    )

    response = _staff_client().post(
        reverse("admin:ledger_transferpair_add"),
        {"out_txn": out.id, "in_txn": into.id, "confidence": "1", "method": "manual"},
    )

    assert response.status_code == 200, response
    errors = response.context["adminform"].form.errors
    assert "This transaction no longer exists." in str(errors["in_txn"])
    assert not TransferPair.objects.exists()
    assert _kinds(out) == ["spend"]


@pytest.mark.django_db(transaction=True)
def test_an_admin_pair_delete_during_the_transfers_stage_on_the_same_legs_finishes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The stage judges the auto pair (out, stale) no longer a transfer, since the amounts
    # differ, and pairs `out` with `spare` instead. Meanwhile the admin deletes the pair.
    out, stale, spare = _leg(-2500), _leg(2400), _leg(2500)
    pair = _pair(out, stale, method="auto")
    watcher = _other_session()
    paused = threading.Event()
    deleted = threading.Event()
    real = legs.hold_legs

    def hold_legs(*args: Any, **kwargs: Any) -> dict[int, Transaction]:
        # The stage has read the pairs but holds no lock of its own yet. Let the admin
        # delete run until it finishes or waits on the stage, then go on.
        if threading.current_thread().name == "stage" and not paused.is_set():
            paused.set()
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline and not deleted.is_set():
                row = watcher.execute(_WAITING).fetchone()
                if row and row[0]:
                    break
                time.sleep(0.02)
        return real(*args, **kwargs)

    monkeypatch.setattr(legs, "hold_legs", hold_legs)
    client = _staff_client()
    outcomes: dict[str, object] = {}

    def delete() -> object:
        try:
            return client.post(
                reverse("admin:ledger_transferpair_delete", args=[pair.id]), {"post": "yes"}
            )
        finally:
            deleted.set()

    stage = _run("stage", lambda: match_window(NOVEMBER), outcomes)
    admin = _run("admin", delete, outcomes)
    stage.start()
    assert paused.wait(10), outcomes
    admin.start()
    stage.join(30)
    admin.join(30)
    watcher.close()

    response = outcomes["admin"]
    assert isinstance(response, HttpResponse), response
    assert response.status_code == 302, response.content
    assert getattr(outcomes["stage"], "ok", None) is True, outcomes["stage"]
    assert list(TransferPair.objects.values_list("out_txn_id", "in_txn_id")) == [(out.id, spare.id)]
    assert _kinds(stale) == ["income"]
    connection.close()


def _lock_row_and_wait(row_id: int, got: threading.Event, done: threading.Event) -> None:
    """In a session of its own, lock a transaction row, note when it has it, then commit."""
    session = _other_session()
    try:
        with session.transaction():
            session.execute("select id from ledger_transaction where id = %s for update", (row_id,))
            got.set()
            done.wait(10)
    finally:
        session.close()


@pytest.mark.django_db(transaction=True)
def test_a_session_waiting_on_a_leg_gets_it_when_the_release_rolls_back_to_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # An edit moves the pair from `into` to `spare` between the delete's read and its
    # locks, so the first try locks `into` and then lets it go to read again. A session
    # stuck on `into` must get it then, not only once the delete commits.
    out, into, spare = _leg(-2500), _leg(2500), _leg(2500)
    pair = _pair(out, into)
    watcher = _other_session()
    got, done = threading.Event(), threading.Event()
    waiter = threading.Thread(target=_lock_row_and_wait, args=(into.id, got, done))
    seen: dict[str, bool] = {}
    real = legs.hold_legs

    def hold_legs(*args: Any, **kwargs: Any) -> dict[int, Transaction]:
        if "first" not in seen:
            other = _other_session()
            try:
                _move(other, pair, into, spare)
            finally:
                other.close()
            held = real(*args, **kwargs)
            seen["first"] = True
            waiter.start()
            seen["blocked"] = _wait_until_blocked(watcher)
            seen["got_while_held"] = got.is_set()
            return held
        # The second try: the first rolled back to its savepoint, and the delete has not
        # committed yet.
        seen["got_after_rollback"] = got.wait(5)
        done.set()
        return real(*args, **kwargs)

    monkeypatch.setattr(legs, "hold_legs", hold_legs)
    outcomes: dict[str, object] = {}
    release = _run(
        "release", lambda: legs.release_pairs(TransferPair.objects.filter(id=pair.id)), outcomes
    )
    release.start()
    release.join(30)
    done.set()
    if waiter.ident is not None:  # started
        waiter.join(15)
    watcher.close()

    assert outcomes.get("release", "missing") is None, outcomes
    assert seen == {
        "first": True,
        "blocked": True,
        "got_while_held": False,
        "got_after_rollback": True,
    }
    assert not TransferPair.objects.exists()
    assert _kinds(out, into, spare) == ["spend", "income", "income"]


@pytest.mark.django_db(transaction=True)
def test_an_admin_pair_delete_waiting_on_legs_the_transfers_stage_holds_finishes_after_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The other order from the test above: the stage already holds the legs of the stale
    # auto pair (out, stale) when the admin deletes that pair, so the delete waits for the
    # stage to commit and must then finish cleanly on what the stage left.
    out, stale, spare = _leg(-2500), _leg(2400), _leg(2500)
    pair = _pair(out, stale, method="auto")
    watcher = _other_session()
    holding = threading.Event()
    deleted = threading.Event()
    seen: dict[str, bool] = {}
    real = legs.hold_legs

    def hold_legs(*args: Any, **kwargs: Any) -> dict[int, Transaction]:
        held = real(*args, **kwargs)
        if threading.current_thread().name == "stage" and not holding.is_set():
            holding.set()
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline and not deleted.is_set():
                row = watcher.execute(_WAITING).fetchone()
                if row and row[0]:
                    seen["admin_waited"] = True
                    break
                time.sleep(0.02)
        return held

    monkeypatch.setattr(legs, "hold_legs", hold_legs)
    client = _staff_client()
    outcomes: dict[str, object] = {}

    def delete() -> object:
        try:
            return client.post(
                reverse("admin:ledger_transferpair_delete", args=[pair.id]), {"post": "yes"}
            )
        finally:
            deleted.set()

    stage = _run("stage", lambda: match_window(NOVEMBER), outcomes)
    admin = _run("admin", delete, outcomes)
    stage.start()
    assert holding.wait(10), outcomes
    admin.start()
    stage.join(30)
    admin.join(30)
    watcher.close()

    assert seen == {"admin_waited": True}
    response = outcomes["admin"]
    assert isinstance(response, HttpResponse), response
    assert response.status_code == 302, response.content
    assert getattr(outcomes["stage"], "ok", None) is True, outcomes["stage"]
    pairs = list(TransferPair.objects.values_list("out_txn_id", "in_txn_id"))
    assert pairs == [(out.id, spare.id)]
    paired = {i for p in pairs for i in p}
    transfers = set(Transaction.objects.filter(flow_kind="transfer").values_list("id", flat=True))
    assert transfers <= paired
    assert _kinds(stale) == ["income"]


@pytest.mark.django_db(transaction=True)
def test_releasing_two_pairs_when_one_vanished_before_the_lock_still_reclassifies_its_legs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Something deletes the second pair's row between the read and the lock and leaves its
    # legs marked as transfers. They are in no pair now, so they must not stay transfers.
    a_out, a_in, b_out, b_in = _leg(-2500), _leg(2500), _leg(-1200), _leg(1200)
    first, second = _pair(a_out, a_in), _pair(b_out, b_in)
    _before_the_lock(
        monkeypatch,
        lambda other, _: other.execute(
            "delete from ledger_transferpair where id = %s", (second.id,)
        ),
    )

    legs.release_pairs(TransferPair.objects.filter(id__in=[first.id, second.id]))

    assert not TransferPair.objects.exists()
    assert _kinds(a_out, a_in, b_out, b_in) == ["spend", "income", "spend", "income"]
