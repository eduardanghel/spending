"""The one order that transaction rows are locked in, so no two writers deadlock.

Debits come before credits, and each in id order. Postgres locks a `SELECT ... FOR UPDATE`
in the order the rows are returned, so every lock query on transactions orders by
`DEBITS_FIRST`. A writer locks every row it will change in one such statement, because a
second statement could need a debit after the first took credits. A purchase is a debit
and its refunds are credits, so an edit to a purchase and the refunds stage both take the
purchase first. `docs/architecture.md` section 5 lists the one exception.
"""

from django.db.models import BooleanField, ExpressionWrapper, Q

DEBITS_FIRST = (ExpressionWrapper(Q(amount__gte=0), output_field=BooleanField()), "id")
