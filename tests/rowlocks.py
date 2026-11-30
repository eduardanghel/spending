"""Helpers for tests of the order transaction rows are locked in (`ledger.locking`).

Concurrency tests start two writers in an order that would deadlock if either took its
locks out of order. Each step waits for an explicit signal that the other side is stuck
on a lock, read from `pg_locks`, so a slow thread can't make a broken order pass.
"""

import time

import pytest
from django.db import connection

# How `DEBITS_FIRST` reads at the end of a lock query on transaction rows. A query that
# selects only the id orders by its first column, `1`.
DEBITS_FIRST_LOCK = (
    r'ORDER BY "ledger_transaction"\."amount" >= 0 ASC, (?:"ledger_transaction"\."id"|1) ASC '
    r"FOR UPDATE"
)

_BLOCKED = "select exists(select 1 from pg_locks where pid = %s and not granted)"


def backend_pid() -> int:
    """The Postgres backend serving this thread's database connection."""
    with connection.cursor() as cursor:
        cursor.execute("select pg_backend_pid()")
        row = cursor.fetchone()
    assert row is not None
    return int(row[0])


def wait_until_blocked(pid: int, timeout: float = 10) -> None:
    """Return once backend `pid` waits for a lock. Fails the test if it never does."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with connection.cursor() as cursor:
            cursor.execute(_BLOCKED, [pid])
            row = cursor.fetchone()
        if row is not None and row[0]:
            return
        time.sleep(0.01)
    pytest.fail(f"backend {pid} never waited for a lock")
