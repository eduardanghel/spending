"""Edit a month's budgets. Limits are in the reporting currency."""

from collections.abc import Mapping
from datetime import date

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import connection, transaction

from insights import selectors
from insights.models import Budget
from ledger.models import Category

# Fixed key for pg_advisory_xact_lock, held by every budget edit. job_lock's keys come from
# hashtext(), a 32-bit int, so a key above 2**31 can't collide with them. The import lock's
# keys are 64-bit hashtextextended() values, so a clash with those is astronomically
# unlikely but not impossible. It would only make one wait for the other.
BUDGET_EDIT_LOCK = 0x6275646765747321  # "budgets!"


def set_budgets(month: date, limits: Mapping[int, int | None]) -> None:
    """Upsert `month`'s limits; a limit of None removes that category's row.
    If that leaves the month empty, a row without a limit stays so the removal sticks.

    A month with no budgets of its own shows the previous month's (see `budget_limits`).
    Editing it would silently drop those, so they are copied in first. Nothing is written
    when any category is unknown or any limit is negative.

    Edits queue on an advisory lock, so two first edits of a month can't both copy in:
    the second waits, then sees the first's rows and edits on top of them."""
    if month.day != 1:
        raise ValidationError("A budget month starts on the 1st.")
    currency = settings.REPORTING_CURRENCY
    with transaction.atomic():
        with connection.cursor() as cursor:
            cursor.execute("select pg_advisory_xact_lock(%s)", [BUDGET_EDIT_LOCK])
        known = set(Category.objects.filter(id__in=limits).values_list("id", flat=True))
        errors = {}
        for category_id, limit in limits.items():
            if category_id not in known:
                errors[str(category_id)] = "Unknown category."
            elif limit is not None and limit < 0:
                errors[str(category_id)] = "A limit can't be negative."
        if errors:
            raise ValidationError(errors)
        if not Budget.objects.filter(month=month).exists():
            for category_id, (limit, cur) in selectors.budget_limits(month).items():
                Budget.objects.create(
                    category_id=category_id, month=month, limit=limit, currency=cur
                )
        removed = [category_id for category_id, limit in limits.items() if limit is None]
        for category_id, limit in limits.items():
            if limit is None:
                Budget.objects.filter(month=month, category_id=category_id).delete()
            else:
                Budget.objects.update_or_create(
                    month=month,
                    category_id=category_id,
                    defaults={"limit": limit, "currency": currency},
                )
        if removed and not Budget.objects.filter(month=month).exists():
            # An empty month would read the previous month's limits again. A row with no
            # limit keeps the month "edited", so the removal sticks.
            Budget.objects.bulk_create(
                Budget(category_id=category_id, month=month, limit=None, currency=currency)
                for category_id in removed
            )
