import threading
from collections.abc import Iterator

import psycopg
import pytest
from django.conf import settings

from ops.locks import job_lock

pytestmark = pytest.mark.django_db(transaction=True)

_KEY = "select pg_try_advisory_lock(hashtext('job:' || %s))"
_FREE = "select pg_advisory_unlock(hashtext('job:' || %s))"


@pytest.fixture
def other_session() -> Iterator[psycopg.Connection]:
    db = settings.DATABASES["default"]
    conn = psycopg.connect(
        dbname=db["NAME"],
        user=db["USER"],
        password=db["PASSWORD"],
        host=db["HOST"],
        port=db["PORT"] or None,
        autocommit=True,
    )
    yield conn
    conn.close()


def _hold(conn: psycopg.Connection, name: str) -> None:
    row = conn.execute(_KEY, (name,)).fetchone()
    assert row == (True,)


def test_lock_is_obtained_and_released() -> None:
    with job_lock("t-free") as got:
        assert got is True
    with job_lock("t-free") as again:
        assert again is True


def test_lock_not_obtained_while_another_session_holds_it(
    other_session: psycopg.Connection,
) -> None:
    _hold(other_session, "t-held")
    with job_lock("t-held") as got:
        assert got is False
    # The failed attempt must not have released the other session's lock.
    assert other_session.execute(_FREE, ("t-held",)).fetchone() == (True,)


def test_different_names_do_not_block_each_other(other_session: psycopg.Connection) -> None:
    _hold(other_session, "t-a")
    with job_lock("t-b") as got:
        assert got is True


def test_wait_gets_lock_once_released(other_session: psycopg.Connection) -> None:
    _hold(other_session, "t-wait")
    sleeps: list[float] = []

    def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        if len(sleeps) == 2:
            other_session.execute(_FREE, ("t-wait",))

    with job_lock("t-wait", wait_seconds=30, poll=0.5, sleep=fake_sleep) as got:
        assert got is True
    assert sleeps == [0.5, 0.5]


def test_wait_gives_up_after_the_deadline(other_session: psycopg.Connection) -> None:
    _hold(other_session, "t-giveup")
    sleeps: list[float] = []
    with job_lock("t-giveup", wait_seconds=2, poll=1.0, sleep=sleeps.append) as got:
        assert got is False
    assert sleeps == [1.0, 1.0]


def test_unlocks_when_the_body_raises(other_session: psycopg.Connection) -> None:
    with pytest.raises(RuntimeError), job_lock("t-raise"):
        raise RuntimeError("boom")
    assert other_session.execute(_KEY, ("t-raise",)).fetchone() == (True,)


def test_lock_released_from_same_connection_in_threads() -> None:
    results: list[bool] = []

    def worker() -> None:
        from django.db import connection

        with job_lock("t-thread") as got:
            results.append(got)
        connection.close()

    t = threading.Thread(target=worker)
    t.start()
    t.join()
    assert results == [True]
