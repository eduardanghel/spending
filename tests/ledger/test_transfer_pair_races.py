"""The transfer-pair admin against edits and syncs that land while it works (#315).

Each test makes the other writer act at the one moment that matters, through a second
database session or a second thread, so the race happens every run rather than once a
month. A pair's legs decide whether a row counts as spend, so none of these may leave a
leg marked as a transfer with no pair, or undo an edit nobody saw.
"""

from typing import Any

import pytest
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
