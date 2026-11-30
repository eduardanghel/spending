"""Seeded data, such as 0002's categories, survives for every test that runs in a transaction.

A `transaction=True` test can't roll back, so Django flushes every table after it, seeded
rows included. The migration tests are such tests. `serialized_rollback` doesn't help: it
restores the data at the start of its own test and still flushes at the end. What keeps the
seeds is the order. pytest-django runs every transactional test after all the others, as
Django's runner does, and xdist's default `load` mode hands each worker its tests in that
order (`--dist loadfile` or `loadgroup` would not). So no test that rolls back ever follows
a flush. A transactional test that reads seeded rows has to seed them itself or use
`serialized_rollback`.
"""

import pytest
from django.test import TestCase, TransactionTestCase
from pytest_django.fixtures import validate_django_db


def _transactional(item: pytest.Item) -> bool | None:
    """True for a test that runs in a transaction, False for one that rolls back, else None."""
    cls = getattr(item, "cls", None)
    if cls is not None and issubclass(cls, TransactionTestCase):
        return not issubclass(cls, TestCase)
    fixtures = getattr(item, "fixturenames", ())
    if "transactional_db" in fixtures or "live_server" in fixtures:
        return True
    marker = item.get_closest_marker("django_db")
    if marker is not None:
        transaction, reset_sequences, *_ = validate_django_db(marker)
        return bool(transaction or reset_sequences)
    return False if "db" in fixtures else None


def test_every_transactional_test_runs_after_the_ones_that_roll_back(
    request: pytest.FixtureRequest,
) -> None:
    kinds = [_transactional(item) for item in request.session.items]
    first_flush = next((i for i, k in enumerate(kinds) if k), len(kinds))
    late = [
        item.nodeid
        for item, kind in zip(request.session.items[first_flush:], kinds[first_flush:], strict=True)
        if kind is False
    ]
    assert late == []


def test_the_order_check_sees_both_kinds_of_test(request: pytest.FixtureRequest) -> None:
    """Run with the suite, the check above must have something on each side to compare."""
    names = {item.nodeid for item in request.session.items}
    migration = "tests/ledger/test_fold_rules_migration.py"
    if not any(n.startswith(migration) for n in names):
        pytest.skip("run alone, without the migration tests")
    kinds = {_transactional(item) for item in request.session.items}
    assert {True, False} <= kinds
