"""Helpers for tests of the order transaction rows are locked in (`ledger.locking`).

Concurrency tests start two writers in an order that would deadlock if either took its
locks out of order. Each step waits for an explicit signal that the other side is stuck
on a lock, read from `pg_locks`, so a slow thread can't make a broken order pass.
"""

import re
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

import pytest
from django.db import connection

# How `DEBITS_FIRST` reads at the end of a lock query on transaction rows. A query that
# selects only the id orders by its first column, `1`.
DEBITS_FIRST_LOCK = (
    r'ORDER BY "ledger_transaction"\."amount" >= 0 ASC, (?:"ledger_transaction"\."id"|1) ASC '
    r"FOR UPDATE"
)

# Postgres puts SKIP LOCKED or NOWAIT after the OF list, so both can follow either form.
_LOCK_CLAUSE = re.compile(r" FOR (?:NO KEY )?UPDATE(?: OF .*?)?(?: SKIP LOCKED| NOWAIT)?$")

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


def row_locks(queries: list[dict[str, str]]) -> list[str]:
    """The statements among `queries` that lock transaction rows, in the order they ran."""
    return [q["sql"] for q in queries if _LOCK_CLAUSE.search(q["sql"]) and _table(q["sql"])]


def _table(sql: str) -> bool:
    """Whether the query reads from transaction rows, ignoring the tables of subqueries."""
    found = re.match(r'SELECT .*? FROM "(\w+)"', sql)
    return found is not None and found.group(1) == "ledger_transaction"


def rows_locked_by(sql: str) -> set[int]:
    """The ids a lock query took, found by running it again without the lock.

    The query's first column must be the row id, as it is for model rows and `values("id")`.
    Run it in the same transaction as the lock, or before anything changes the rows.
    """
    with connection.cursor() as cursor:
        cursor.execute(_LOCK_CLAUSE.sub("", sql).replace("%", "%%"))
        return {row[0] for row in cursor.fetchall()}


@contextmanager
def after_row_lock(commit: Callable[[], None]) -> Iterator[None]:
    """Run `commit` just after the first statement that locks transaction rows.

    It runs on the same connection, inside the writer's transaction, so it stands in for
    another writer's commit landing then: every later read sees what it changed, but the
    lock never took it. It can't show what a second writer would wait for."""
    done: list[bool] = []

    def wrapper(execute: Any, sql: str, params: Any, many: bool, context: Any) -> Any:
        result = execute(sql, params, many, context)
        if not done and row_locks([{"sql": sql}]):
            done.append(True)
            commit()
        return result

    with connection.execute_wrapper(wrapper):
        yield
    assert done, "nothing locked transaction rows"


def rows_updated_by(sql: str) -> set[int] | None:
    """The ids an update of transaction rows names in `id IN (...)`, or None if it is not
    such an update. The ids come from the SQL Django logged, with its values filled in."""
    if not sql.startswith('UPDATE "ledger_transaction" '):
        return None
    found = re.search(r'"ledger_transaction"\."id" IN \(([\d, ]+)\)', sql)
    assert found, sql
    return {int(i) for i in found.group(1).split(",")}
