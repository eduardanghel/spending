"""Keep a child's is_spend equal to its parent's in the database.

Spend by category adds up to total spend only if every branch is all spend or all not
spend. `Category.clean()` checks it, but `objects.create`, `save()` without `full_clean()`
and `QuerySet.update` skip `clean()`, so the rule has to hold for every write, as the depth
rule does since 0012.

It is an AFTER row trigger, so it runs once the whole statement is done and sees every row
the statement changed. A single UPDATE that flips a parent and its children together
passes, which is how `ledger.services.categories.set_branch_is_spend` does it. The trigger
is a deferrable constraint trigger, initially immediate, so a transaction that has to flip
a branch in several statements can `SET CONSTRAINTS category_same_is_spend DEFERRED` and be
checked at commit. Because a deferred check runs later, it reads the row as it is then, not `NEW`.

A child added while another transaction flips its branch mustn't pass against the old
is_spend. So the check locks the parent `FOR SHARE` before reading it, which waits for the
flip to commit. The other way round, a flip that runs after a child was added checks the
children with a fresh snapshot, sees the new child, and is refused.

Existing rows aren't re-checked here; `manage.py category_check` reports any that break
the rule. Adding a trigger changes no columns, so code from before this migration keeps
working.
"""

from django.db import migrations

FORWARD = """
CREATE FUNCTION ledger_category_same_is_spend() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    current_parent bigint;
    current_spend boolean;
    parent_spend boolean;
BEGIN
    SELECT parent_id, is_spend INTO current_parent, current_spend
        FROM ledger_category WHERE id = NEW.id;
    IF NOT FOUND THEN
        RETURN NULL;
    END IF;
    IF current_parent IS NOT NULL THEN
        SELECT is_spend INTO parent_spend FROM ledger_category
            WHERE id = current_parent
            FOR SHARE;
        IF parent_spend IS DISTINCT FROM current_spend THEN
            RAISE EXCEPTION 'a child category must have the same is_spend as its parent: %',
                NEW.id
                USING ERRCODE = 'check_violation', CONSTRAINT = 'category_same_is_spend';
        END IF;
    END IF;
    IF EXISTS (
        SELECT 1 FROM ledger_category WHERE parent_id = NEW.id AND is_spend <> current_spend
    ) THEN
        RAISE EXCEPTION 'a child category must have the same is_spend as its parent: '
            'children of % disagree', NEW.id
            USING ERRCODE = 'check_violation', CONSTRAINT = 'category_same_is_spend';
    END IF;
    RETURN NULL;
END;
$$;

CREATE CONSTRAINT TRIGGER category_same_is_spend
    AFTER INSERT OR UPDATE OF parent_id, is_spend ON ledger_category
    DEFERRABLE INITIALLY IMMEDIATE
    FOR EACH ROW EXECUTE FUNCTION ledger_category_same_is_spend();
"""

REVERSE = """
DROP TRIGGER IF EXISTS category_same_is_spend ON ledger_category;
DROP FUNCTION IF EXISTS ledger_category_same_is_spend();
"""


class Migration(migrations.Migration):
    dependencies = [
        ("ledger", "0013_fold_learned_rule_merchants"),
    ]

    operations = [
        migrations.RunSQL(FORWARD, REVERSE),
    ]
