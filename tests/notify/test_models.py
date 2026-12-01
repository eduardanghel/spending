"""Delivery state: the data migration keeps queued rows from going out as a burst."""

import pytest
from django.db import connection
from django.db.migrations.executor import MigrationExecutor

BEFORE = [("notify", "0002_notification_types")]
AFTER = [("notify", "0004_skip_existing")]
MIDDLE = [("notify", "0003_delivery_state")]


def _model(nodes: list[tuple[str, str]]):  # type: ignore[no-untyped-def]
    state = MigrationExecutor(connection).loader.project_state(nodes)
    return state.apps.get_model("notify", "Notification")


@pytest.mark.django_db(transaction=True)
def test_existing_rows_become_skipped_before_sending() -> None:
    try:
        MigrationExecutor(connection).migrate(BEFORE)
        old = _model(BEFORE)
        old.objects.create(type="weekly_digest", dedupe_key="a")
        old.objects.create(type="month_end", dedupe_key="b")

        MigrationExecutor(connection).migrate(AFTER)
        new = _model(AFTER)
        assert {(n.status, n.last_error) for n in new.objects.all()} == {
            ("skipped", "before_sending")
        }
        assert new.objects.count() == 2

        # A row queued after the migration is untouched by the reverse.
        new.objects.create(type="month_end", dedupe_key="c", status="sent")

        MigrationExecutor(connection).migrate(MIDDLE)
        mid = _model(MIDDLE)
        got = {n.dedupe_key: (n.status, n.last_error) for n in mid.objects.all()}
        assert got == {"a": ("pending", ""), "b": ("pending", ""), "c": ("sent", "")}
    finally:
        MigrationExecutor(connection).migrate(
            MigrationExecutor(connection).loader.graph.leaf_nodes()
        )
