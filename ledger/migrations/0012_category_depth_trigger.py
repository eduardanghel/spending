"""Enforce the two-level category tree in the database.

`Category.clean()` already refuses a third level, but `objects.create`, `save()` without
`full_clean()` and `QuerySet.update` all skip it. Spend by category only adds up to total
spend because every child rolls into exactly one top-level parent, so the rule has to
hold for every write.

A check constraint can't look at other rows, so this is a row trigger. It fires only
when `parent_id` is set to something non-null, so renames and `is_spend` flips are
untouched.

Two concurrent writes mustn't each pass the check and build a third level together, for
example one adding C under B while another moves B under A. So the trigger always locks
the parent row `FOR SHARE`, whatever its state, before reading it. The UPDATE already
holds the lock on its own row, so a move waits for any transaction adding a child under
it, and its children check then runs on a fresh snapshot that sees the new child.

Existing rows aren't re-checked: `clean()` has always enforced the rule. Adding a trigger
changes no columns, so code from before this migration keeps working.
"""

from django.db import migrations

FORWARD = """
CREATE FUNCTION ledger_category_two_levels() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    grandparent bigint;
BEGIN
    IF NEW.parent_id IS NULL THEN
        RETURN NEW;
    END IF;
    SELECT parent_id INTO grandparent FROM ledger_category
        WHERE id = NEW.parent_id
        FOR SHARE;
    IF grandparent IS NOT NULL THEN
        RAISE EXCEPTION 'categories are at most two levels deep: % is itself a child',
            NEW.parent_id
            USING ERRCODE = 'check_violation', CONSTRAINT = 'category_two_levels';
    END IF;
    IF TG_OP = 'UPDATE' AND EXISTS (
        SELECT 1 FROM ledger_category WHERE parent_id = NEW.id
    ) THEN
        RAISE EXCEPTION 'categories are at most two levels deep: % has children',
            NEW.id
            USING ERRCODE = 'check_violation', CONSTRAINT = 'category_two_levels';
    END IF;
    RETURN NEW;
END;
$$;

CREATE TRIGGER category_two_levels
    BEFORE INSERT OR UPDATE OF parent_id ON ledger_category
    FOR EACH ROW EXECUTE FUNCTION ledger_category_two_levels();
"""

REVERSE = """
DROP TRIGGER IF EXISTS category_two_levels ON ledger_category;
DROP FUNCTION IF EXISTS ledger_category_two_levels();
"""


class Migration(migrations.Migration):
    dependencies = [
        ("ledger", "0011_rule_pending_category"),
    ]

    operations = [
        migrations.RunSQL(FORWARD, REVERSE),
    ]
