"""Postgres advisory locks, so two runs of the same job never overlap."""

import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager

from django.db import connection

_LOCK = "select pg_try_advisory_lock(hashtext('job:' || %s))"
_UNLOCK = "select pg_advisory_unlock(hashtext('job:' || %s))"


@contextmanager
def job_lock(
    name: str,
    *,
    wait_seconds: float = 0,
    poll: float = 1.0,
    sleep: Callable[[float], None] = time.sleep,
) -> Iterator[bool]:
    """Yield whether we got the lock for `name`, waiting up to `wait_seconds`.

    Advisory locks belong to the DB session, so lock and unlock both use this
    thread's Django connection.
    """
    got = False
    waited = 0.0
    try:
        while True:
            with connection.cursor() as cur:
                cur.execute(_LOCK, [name])
                row = cur.fetchone()
            got = bool(row and row[0])
            if got or waited >= wait_seconds:
                break
            sleep(poll)
            waited += poll
        yield got
    finally:
        if got:
            with connection.cursor() as cur:
                cur.execute(_UNLOCK, [name])
