"""Seed the 19 providers from docs/spec.md "Data sources"."""

from django.apps.registry import Apps
from django.db import migrations
from django.db.backends.base.schema import BaseDatabaseSchemaEditor

# (name, country, connector_type, notes)
INSTITUTIONS = [
    ("Lloyds", "GB", "enable_banking", "Current. PSD2/UK Open Banking"),
    ("HSBC UK", "GB", "enable_banking", "Current"),
    ("Virgin Money", "GB", "enable_banking", "Current"),
    ("Barclaycard", "GB", "enable_banking", "Card"),
    ("M&S Bank", "GB", "enable_banking", "Card"),
    ("Amex UK", "GB", "enable_banking", "Card"),
    ("CCF", "FR", "enable_banking", "Current"),
    ("BNP Paribas", "FR", "enable_banking", "Current"),
    ("BCR", "RO", "enable_banking", "Current"),
    ("CEC Bank", "RO", "enable_banking", "Current. Confirm in Enable Banking's bank list"),
    (
        "Trading 212",
        "GB",
        "trading212",
        "Broker + card. API covers Invest/ISA; card spend via CSV export",
    ),
    ("Schwab", "US", "schwab", "Broker. OAuth; weekly re-login"),
    ("Amex US", "US", "simplefin", "Card. Confirm coverage before paying"),
    ("HSBC US", "US", "simplefin", "Current. Confirm coverage before paying"),
    ("UBS", "CH", "file", "Current. camt.053; no individual access to bLink"),
    ("Swisscard", "CH", "file", "Card. CSV/PDF"),
    ("Alpian", "CH", "file", "Current. CSV/PDF"),
    ("Robinhood", "GB", "file", "Broker. Statement import; no public API"),
    ("Smart Pension", "GB", "manual", "Pension. Monthly balance, push reminder"),
]


def seed(apps: Apps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    Institution = apps.get_model("connections", "Institution")
    for name, country, connector_type, notes in INSTITUTIONS:
        Institution.objects.update_or_create(
            name=name,
            defaults={"country": country, "connector_type": connector_type, "notes": notes},
        )


def unseed(apps: Apps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    Institution = apps.get_model("connections", "Institution")
    Institution.objects.filter(name__in=[row[0] for row in INSTITUTIONS]).delete()


class Migration(migrations.Migration):
    dependencies = [("connections", "0001_initial")]

    operations = [migrations.RunPython(seed, unseed)]
