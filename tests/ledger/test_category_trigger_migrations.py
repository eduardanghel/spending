"""The category tree triggers (0012 and 0014) apply and reverse cleanly.

Staging has applied both, so only these tests show that a rollback past them works and
that applying them again restores the rules.
"""

from collections.abc import Iterator

import pytest
from django.db import IntegrityError, connection, transaction
from django.db.migrations.executor import MigrationExecutor

DEPTH = [("ledger", "0012_category_depth_trigger")]
BEFORE_DEPTH = [("ledger", "0011_rule_pending_category")]
SAME_SPEND = [("ledger", "0014_category_same_is_spend_trigger")]
BEFORE_SAME_SPEND = [("ledger", "0013_fold_learned_rule_merchants")]


def _triggers() -> set[str]:
    with connection.cursor() as cur:
        cur.execute(
            "SELECT tgname FROM pg_trigger WHERE tgrelid = 'ledger_category'::regclass "
            "AND NOT tgisinternal"
        )
        return {name for (name,) in cur.fetchall()}


def _functions() -> set[str]:
    with connection.cursor() as cur:
        cur.execute("SELECT proname FROM pg_proc WHERE proname LIKE 'ledger_category_%%'")
        return {name for (name,) in cur.fetchall()}


def _migrate(target: list[tuple[str, str]]) -> None:
    MigrationExecutor(connection).migrate(target)


def _insert(name: str, parent: int | None, is_spend: bool = True) -> int:
    with connection.cursor() as cur:
        cur.execute(
            "INSERT INTO ledger_category (name, parent_id, is_spend) VALUES (%s, %s, %s) "
            "RETURNING id",
            [name, parent, is_spend],
        )
        row = cur.fetchone()
    assert row is not None
    return int(row[0])


@pytest.fixture
def back_to_latest() -> Iterator[None]:
    yield
    _migrate(MigrationExecutor(connection).loader.graph.leaf_nodes())


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("back_to_latest")
def test_0012_reverses_and_reapplies() -> None:
    _migrate(BEFORE_DEPTH)
    assert "category_two_levels" not in _triggers()
    assert "ledger_category_two_levels" not in _functions()
    top = _insert("Rev Top", None)
    child = _insert("Rev Child", top)
    grandchild = _insert("Rev Grandchild", child)  # nothing refuses it without the trigger
    with connection.cursor() as cur:
        cur.execute("DELETE FROM ledger_category WHERE id = %s", [grandchild])

    _migrate(DEPTH)
    assert "category_two_levels" in _triggers()
    with pytest.raises(IntegrityError, match="two levels"), transaction.atomic():
        _insert("Rev Grandchild", child)


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("back_to_latest")
def test_0014_reverses_and_reapplies() -> None:
    _migrate(BEFORE_SAME_SPEND)
    assert "category_same_is_spend" not in _triggers()
    assert "ledger_category_same_is_spend" not in _functions()
    top = _insert("Rev Spend Top", None)
    odd = _insert("Rev Spend Odd", top, is_spend=False)
    with connection.cursor() as cur:
        cur.execute("DELETE FROM ledger_category WHERE id = %s", [odd])

    _migrate(SAME_SPEND)
    assert "category_same_is_spend" in _triggers()
    with pytest.raises(IntegrityError, match="same is_spend"), transaction.atomic():
        _insert("Rev Spend Odd", top, is_spend=False)
