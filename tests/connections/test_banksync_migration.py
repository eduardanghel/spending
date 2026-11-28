"""The BankSync data migration moves banks by type, and restores them on reverse."""

import pytest
from django.db import connection
from django.db.migrations.executor import MigrationExecutor

SCHEMA = [("connections", "0004_account_history_start_connection_external_id_and_more")]
DATA = [("connections", "0005_banksync_institutions")]


def _types(executor: MigrationExecutor, target: list[tuple[str, str]]) -> dict[str, str]:
    inst = executor.loader.project_state(target).apps.get_model("connections", "Institution")
    return dict(inst.objects.values_list("name", "connector_type"))


@pytest.mark.django_db(transaction=True)
def test_migration_moves_by_type_and_round_trips() -> None:
    executor = MigrationExecutor(connection)
    try:
        executor.migrate(SCHEMA)
        executor = MigrationExecutor(connection)
        inst = executor.loader.project_state(SCHEMA).apps.get_model("connections", "Institution")
        # Invented names: the migration must not care what a provider is called.
        inst.objects.create(name="Synthetic Old EB", country="GB", connector_type="enable_banking")
        inst.objects.create(name="Synthetic Old SF", country="US", connector_type="simplefin")
        inst.objects.create(name="Synthetic Manual", country="GB", connector_type="manual")

        executor.migrate(DATA)
        executor = MigrationExecutor(connection)
        assert _types(executor, DATA) == {
            "Synthetic Old EB": "banksync",
            "Synthetic Old SF": "banksync",
            "Synthetic Manual": "manual",
        }

        executor.migrate(SCHEMA)
        executor = MigrationExecutor(connection)
        assert _types(executor, SCHEMA) == {
            "Synthetic Old EB": "enable_banking",
            "Synthetic Old SF": "enable_banking",
            "Synthetic Manual": "manual",
        }
    finally:
        MigrationExecutor(connection).migrate(
            MigrationExecutor(connection).loader.graph.leaf_nodes()
        )
