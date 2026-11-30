"""The data migration folds learned rules' merchants without deleting any rule."""

import pytest
from django.db import connection
from django.db.migrations.executor import MigrationExecutor

BEFORE = [("ledger", "0012_category_depth_trigger")]
AFTER = [("ledger", "0013_fold_learned_rule_merchants")]


@pytest.mark.django_db(transaction=True)
def test_migration_folds_learned_rules_and_switches_off_clashes() -> None:
    executor = MigrationExecutor(connection)
    try:
        executor.migrate(BEFORE)
        apps = MigrationExecutor(connection).loader.project_state(BEFORE).apps
        Rule, Category = apps.get_model("ledger", "Rule"), apps.get_model("ledger", "Category")
        cat = Category.objects.create(name="Synthetic Groceries")

        def rule(merchant: str, source: str = "learned") -> int:
            made = Rule.objects.create(
                source=source, match_merchant_exact=merchant, set_category=cat
            )
            return int(made.pk)

        alone = rule("  Market  HALL ")
        typed = rule("Corner Grocer")  # older, typed into the admin
        taught = rule("corner grocer")  # newer, made by the review service
        first, second = rule("Bike SHOP"), rule("bike  shop")  # neither folded
        manual = rule("Manual  Shop", source="manual")

        MigrationExecutor(connection).migrate(AFTER)
        Rule = (
            MigrationExecutor(connection)
            .loader.project_state(AFTER)
            .apps.get_model("ledger", "Rule")
        )
        got = {r.pk: (r.match_merchant_exact, r.is_active) for r in Rule.objects.all()}
        assert got == {
            alone: ("market hall", True),
            typed: ("Corner Grocer", False),
            taught: ("corner grocer", True),
            first: ("bike shop", True),
            second: ("bike  shop", False),
            manual: ("Manual  Shop", True),
        }
    finally:
        MigrationExecutor(connection).migrate(
            MigrationExecutor(connection).loader.graph.leaf_nodes()
        )
