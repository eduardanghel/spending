"""The transfer-pair admin against edits and syncs that land while it works (#315).

Each test makes the other writer act at the one moment that matters, through a second
database session or a second thread, so the race happens every run rather than once a
month. A pair's legs decide whether a row counts as spend, so none of these may leave a
leg marked as a transfer with no pair, or undo an edit nobody saw.
"""

from typing import Any

import pytest
from django.test import Client
from django.urls import reverse

from connections.models import Account
from ledger.models import Transaction, TransferPair
from ledger.services import legs
from tests.factories import AccountFactory, TransactionFactory
from tests.ledger.test_refund_link_race import (
    _other_session,
    _staff_client,
)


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
