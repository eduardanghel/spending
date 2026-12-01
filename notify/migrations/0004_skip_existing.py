"""Rows queued before sending existed must never go out as a burst on the first deploy."""

from django.apps.registry import Apps
from django.db import migrations
from django.db.backends.base.schema import BaseDatabaseSchemaEditor

CODE = "before_sending"


def skip_existing(apps: Apps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    apps.get_model("notify", "Notification").objects.filter(status="pending").update(
        status="skipped", last_error=CODE
    )


def restore_pending(apps: Apps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    apps.get_model("notify", "Notification").objects.filter(
        status="skipped", last_error=CODE
    ).update(status="pending", last_error="")


class Migration(migrations.Migration):
    dependencies = [("notify", "0003_delivery_state")]

    operations = [migrations.RunPython(skip_existing, restore_pending)]
