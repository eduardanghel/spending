"""The one order that transaction rows are locked in, so no two writers deadlock.

Debits come before credits, and each in id order. An edit to a purchase locks it and then
the refunds that follow it, so the refunds stage locks the purchases it may copy from
before its candidates, and any statement that locks a mix of both sorts orders by
`DEBITS_FIRST`. Postgres locks a `SELECT ... FOR UPDATE` in the order the rows are
returned.
"""

from django.db.models import BooleanField, ExpressionWrapper, Q

DEBITS_FIRST = (ExpressionWrapper(Q(amount__gte=0), output_field=BooleanField()), "id")
