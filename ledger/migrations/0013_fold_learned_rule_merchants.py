"""Fold the merchant of every learned rule, as `Rule.save` now does.

A learned rule typed into the admin could hold an unfolded merchant, which the review
service never finds, so it made a second rule for the same merchant. When folding makes
rules clash, the one already holding the folded text keeps it, because that is the rule the
service has been teaching; with none, the oldest (lowest id) is folded. Every other clashing
rule is switched off with its text unchanged, so nothing is deleted and it stays visible in
the admin. The stage loads only active rules, so their rows move to the kept rule on the
next run. Old code reads folded values just as it did, so this is safe to run under it.

A whitespace-only merchant folds to "". On a rule that matches on nothing else, that would
break `rule_matches_something` and fail the migration, so that rule is switched off with its
text unchanged too. This case was added after staging had run the migration. It changes
nothing for any other rule, so databases that ran the first version end up the same.
"""

from typing import Any

from django.db import migrations


def _fold(text: str) -> str:
    # A copy of ledger.domain.rules.fold, frozen so this migration means the same forever.
    return " ".join(text.casefold().split())


def _matches_more(rule: Any) -> bool:
    return bool(
        rule.match_merchant_regex
        or rule.match_account_id is not None
        or rule.match_amount_min is not None
        or rule.match_amount_max is not None
    )


def fold_learned(apps: Any, schema_editor: Any) -> None:
    Rule = apps.get_model("ledger", "Rule")
    learned = list(Rule.objects.filter(source="learned").order_by("id"))
    taken = {
        r.match_merchant_exact
        for r in learned
        if _fold(r.match_merchant_exact) == r.match_merchant_exact
    }
    for rule in learned:
        folded = _fold(rule.match_merchant_exact)
        if folded == rule.match_merchant_exact:
            continue
        if folded in taken or (folded == "" and not _matches_more(rule)):
            rule.is_active = False
            rule.save(update_fields=["is_active"])
        else:
            taken.add(folded)
            rule.match_merchant_exact = folded
            rule.save(update_fields=["match_merchant_exact"])


class Migration(migrations.Migration):
    dependencies = [("ledger", "0012_category_depth_trigger")]

    operations = [migrations.RunPython(fold_learned, migrations.RunPython.noop)]
