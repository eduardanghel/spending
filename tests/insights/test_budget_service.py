"""set_budgets under concurrency: two first edits of an inheriting month must both land."""

import datetime as dt
import threading
import time
from typing import Any

import psycopg
import pytest
from django.conf import settings
from django.db import connection as db_connection

from insights.models import Budget
from insights.services import budgets as budgets_module
from ledger.models import Category

OCTOBER = dt.date(2026, 10, 1)
NOVEMBER = dt.date(2026, 11, 1)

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


@pytest.mark.django_db(transaction=True)
def test_two_first_edits_of_an_inheriting_month_both_succeed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    food = Category.objects.create(name="Synthetic food")
    travel = Category.objects.create(name="Synthetic travel")
    fun = Category.objects.create(name="Synthetic fun")
    for category in (food, travel, fun):
        Budget.objects.create(category=category, month=OCTOBER, limit=1000, currency="GBP")

    # The first edit stops after its copy-in, before it commits, until the second edit is
    # blocked on a database lock (or 3 seconds pass). Without serialising first edits, the
    # second copies in too and hits the unique constraint once the first commits.
    real_upsert = Budget.objects.update_or_create
    paused = threading.Event()
    watcher = _other_session()

    def upsert(*args: Any, **kwargs: Any) -> Any:
        if threading.current_thread().name == "first" and not paused.is_set():
            paused.set()
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline:
                row = watcher.execute(_WAITING).fetchone()
                if row and row[0]:
                    break
                time.sleep(0.02)
        return real_upsert(*args, **kwargs)

    monkeypatch.setattr(Budget.objects, "update_or_create", upsert)
    edits = {"first": {food.id: 500}, "second": {travel.id: 700}}
    outcomes: dict[str, Exception | None] = {}

    def edit() -> None:
        name = threading.current_thread().name
        try:
            budgets_module.set_budgets(NOVEMBER, edits[name])
            outcomes[name] = None
        except Exception as exc:
            outcomes[name] = exc
        finally:
            db_connection.close()

    threads = {name: threading.Thread(target=edit, name=name) for name in edits}
    threads["first"].start()
    assert paused.wait(10), outcomes
    threads["second"].start()
    for thread in threads.values():
        thread.join(30)
    watcher.close()

    assert outcomes == {"first": None, "second": None}
    rows = Budget.objects.filter(month=NOVEMBER)
    assert sorted(rows.values_list("category_id", "limit")) == sorted(
        [(food.id, 500), (travel.id, 700), (fun.id, 1000)]
    )
