"""A hand refund link saved in the admin while a pairing commits (#288).

Whichever of the two comes second must wait for the first and then refuse, so a link
never ends up on a transfer leg. The race is forced: one side pauses inside its
transaction until `pg_locks` shows the other waiting.
"""

import threading
import time
from typing import Any

import psycopg
import pytest
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import connection as db_connection
from django.http import HttpResponse
from django.test import Client
from django.urls import reverse

from connections.models import Account
from ledger.admin import RefundLinkAdmin
from ledger.models import RefundLink, Transaction, TransferPair
from ledger.services.flow import reclassify as real_reclassify
from ledger.services.review import pair_with
from tests.factories import AccountFactory, TransactionFactory


def _row(account: Account, amount: int, day: str, merchant: str = "Corner Grocer") -> Transaction:
    kind = "spend" if amount < 0 else "income"
    return TransactionFactory.create(
        account=account,
        amount=amount,
        booked_on=day,
        merchant=merchant,
        flow_kind=kind,
        converted=True,
    )


# Sessions on this test database stuck waiting for a lock.
_WAITING = """
    select count(*) from pg_locks l join pg_stat_activity a using (pid)
    where not l.granted and a.datname = current_database()
"""


def _other_session() -> psycopg.Connection:
    db = settings.DATABASES["default"]
    return psycopg.connect(
        dbname=db["NAME"],
        user=db["USER"],
        password=db["PASSWORD"],
        host=db["HOST"],
        port=db["PORT"] or None,
        autocommit=True,
    )


def _wait_until_blocked(watcher: psycopg.Connection, seconds: float = 3) -> bool:
    """Whether another session came to wait on a lock within `seconds`."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        row = watcher.execute(_WAITING).fetchone()
        if row and row[0]:
            return True
        time.sleep(0.02)
    return False


def _staff_client() -> Client:
    client = Client()
    user = get_user_model().objects.create_superuser("staff", "staff@example.com", "pw")
    client.force_login(user)
    return client


def _race_rows(linked_leg: str) -> tuple[Transaction, Transaction, Transaction, Transaction]:
    """The two legs of a pairing, and the refund and purchase of a hand link on one leg.

    `linked_leg` "credit": the incoming leg is the link's refund. "debit": the outgoing
    leg is the link's purchase.
    """
    home, other = AccountFactory.create(), AccountFactory.create()
    if linked_leg == "credit":
        out = _row(other, -2500, "2026-11-12", merchant="Transfer")
        into = _row(home, 2500, "2026-11-12")
        return out, into, into, _row(home, -2500, "2026-11-10")
    out = _row(home, -2500, "2026-11-10")
    into = _row(other, 2500, "2026-11-10", merchant="Transfer")
    return out, into, _row(home, 700, "2026-11-20"), out


def _run(name: str, target: Any, outcomes: dict[str, object]) -> threading.Thread:
    def body() -> None:
        try:
            outcomes[name] = target()
        except Exception as exc:
            outcomes[name] = exc
        finally:
            db_connection.close()

    return threading.Thread(target=body, name=name)


def _post_link(client: Client, refund: Transaction, purchase: Transaction) -> Any:
    return client.post(
        reverse("admin:ledger_refundlink_add"),
        {"refund_txn": refund.id, "original_txn": purchase.id, "method": "manual"},
    )


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("linked_leg", ["credit", "debit"])
def test_a_hand_link_saved_during_a_pairing_waits_and_is_refused(
    monkeypatch: pytest.MonkeyPatch, linked_leg: str
) -> None:
    out, into, refund, purchase = _race_rows(linked_leg)
    client = _staff_client()
    watcher = _other_session()
    paired = threading.Event()
    blocked: list[bool] = []

    def reclassify(ids: Any) -> None:
        # The pair exists but isn't committed. Hold it there until the admin save waits.
        if threading.current_thread().name == "pair":
            paired.set()
            blocked.append(_wait_until_blocked(watcher))
        real_reclassify(ids)

    monkeypatch.setattr("ledger.services.review.reclassify", reclassify)
    outcomes: dict[str, object] = {}
    pairing = _run("pair", lambda: pair_with(out.id, into.id, require_pending=False), outcomes)
    saving = _run("admin", lambda: _post_link(client, refund, purchase), outcomes)

    pairing.start()
    assert paired.wait(10), outcomes
    saving.start()
    pairing.join(30)
    saving.join(30)
    watcher.close()

    assert blocked == [True], "the admin save never waited for the pairing"
    assert outcomes["pair"] is None
    response = outcomes["admin"]
    assert getattr(response, "status_code", None) == 200, response  # the form, with errors
    assert isinstance(response, HttpResponse)
    assert "paired as a transfer" in response.content.decode()
    assert TransferPair.objects.filter(out_txn=out, in_txn=into).exists()
    assert not RefundLink.objects.exists()


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("linked_leg", ["credit", "debit"])
def test_a_pairing_during_a_hand_link_save_waits_and_is_refused(
    monkeypatch: pytest.MonkeyPatch, linked_leg: str
) -> None:
    out, into, refund, purchase = _race_rows(linked_leg)
    client = _staff_client()
    watcher = _other_session()
    validated = threading.Event()
    blocked: list[bool] = []
    real_save = RefundLinkAdmin.save_model

    def save_model(self: RefundLinkAdmin, *args: Any) -> None:
        # The form has been checked but the link isn't saved. Hold it until pairing waits.
        validated.set()
        blocked.append(_wait_until_blocked(watcher))
        real_save(self, *args)

    monkeypatch.setattr(RefundLinkAdmin, "save_model", save_model)
    outcomes: dict[str, object] = {}
    saving = _run("admin", lambda: _post_link(client, refund, purchase), outcomes)
    pairing = _run("pair", lambda: pair_with(out.id, into.id, require_pending=False), outcomes)

    saving.start()
    assert validated.wait(10), outcomes
    pairing.start()
    saving.join(30)
    pairing.join(30)
    watcher.close()

    assert blocked == [True], "the pairing never waited for the admin save"
    assert getattr(outcomes["admin"], "status_code", None) == 302, outcomes  # saved
    assert isinstance(outcomes["pair"], ValidationError), outcomes
    assert "by hand" in str(outcomes["pair"])
    assert not TransferPair.objects.exists()
    assert RefundLink.objects.filter(refund_txn=refund, original_txn=purchase).exists()
