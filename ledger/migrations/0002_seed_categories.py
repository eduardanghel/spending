"""Seed the default two-level category tree (recorded in docs/decisions.md)."""

from django.apps.registry import Apps
from django.db import migrations
from django.db.backends.base.schema import BaseDatabaseSchemaEditor

# (top-level name, is_spend, children). Children inherit is_spend.
TREE: list[tuple[str, bool, list[str]]] = [
    ("Housing", True, ["Rent & mortgage", "Utilities", "Council tax", "Home maintenance"]),
    ("Groceries", True, ["Supermarket", "Convenience store"]),
    ("Eating out", True, ["Restaurants", "Cafes & coffee", "Takeaway & delivery", "Bars & pubs"]),
    ("Transport", True, ["Public transport", "Taxi & rideshare", "Fuel", "Parking", "Car costs"]),
    ("Travel", True, ["Flights", "Accommodation", "Holiday activities"]),
    ("Shopping", True, ["Clothing", "Electronics", "Home & garden", "General merchandise"]),
    ("Bills & subscriptions", True, ["Phone & internet", "Streaming", "Software", "Insurance"]),
    ("Health & fitness", True, ["Pharmacy", "Medical & dental", "Gym & sport"]),
    ("Entertainment", True, ["Events & tickets", "Hobbies", "Books, music & games"]),
    ("Personal & family", True, ["Personal care", "Gifts", "Charity", "Education"]),
    ("Fees & charges", True, ["Bank fees", "Interest charged", "FX fees"]),
    ("Saving & investing", False, ["Savings", "Investments", "Pension contributions"]),
    ("Transfers", False, ["Between own accounts", "Card repayment"]),
    ("Income", False, ["Salary", "Interest received", "Other income"]),
]


def seed(apps: Apps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    Category = apps.get_model("ledger", "Category")
    for top_name, is_spend, children in TREE:
        top, _ = Category.objects.update_or_create(
            name=top_name, parent=None, defaults={"is_spend": is_spend}
        )
        for child in children:
            Category.objects.update_or_create(
                name=child, parent=top, defaults={"is_spend": is_spend}
            )


def unseed(apps: Apps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    Category = apps.get_model("ledger", "Category")
    tops = Category.objects.filter(parent=None, name__in=[t[0] for t in TREE])
    Category.objects.filter(parent__in=tops).delete()
    tops.delete()


class Migration(migrations.Migration):
    dependencies = [("ledger", "0001_initial")]

    operations = [migrations.RunPython(seed, unseed)]
