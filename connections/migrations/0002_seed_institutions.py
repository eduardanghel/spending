"""Formerly seeded the 19 providers named in docs/spec.md. Now it does nothing.

Providers are data, not code (docs/architecture.md, "Providers are data"; issue #91).
Institution rows come from an aggregator's discovery or from the admin, so a fresh
database starts with none. Databases that already ran the old version keep their rows:
they're ordinary data now, and Eddie can edit or delete them in the admin.

The migration stays in the graph, as a no-op, because later migrations depend on it.
"""

from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [("connections", "0001_initial")]

    operations = [migrations.RunPython(migrations.RunPython.noop, migrations.RunPython.noop)]
