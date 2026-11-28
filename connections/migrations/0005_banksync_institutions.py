"""Move every bank from the old aggregator types to BankSync (Eddie's switch, #1 and #2).

Selects by connector type, never by name, because providers are data (#91). Reverse sets
them all back to Enable Banking: the old SimpleFIN split isn't kept, since the previous
release only displays the value. Notes are left alone. On a fresh database, which holds
no institutions, it changes nothing.
"""

from django.apps.registry import Apps
from django.db import migrations
from django.db.backends.base.schema import BaseDatabaseSchemaEditor

OLD_TYPES = ["enable_banking", "simplefin"]


def to_banksync(apps: Apps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    Institution = apps.get_model("connections", "Institution")
    Institution.objects.filter(connector_type__in=OLD_TYPES).update(connector_type="banksync")


def to_old(apps: Apps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    Institution = apps.get_model("connections", "Institution")
    Institution.objects.filter(connector_type="banksync").update(connector_type="enable_banking")


class Migration(migrations.Migration):
    dependencies = [("connections", "0004_account_history_start_connection_external_id_and_more")]

    operations = [migrations.RunPython(to_banksync, to_old)]
