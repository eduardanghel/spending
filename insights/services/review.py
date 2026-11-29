"""Resolve any review inbox item by its id, and the subscription resolutions (spec S4.4).

Transaction items go to `ledger.services.review`. Subscription items are confirmed or
dismissed here. Every resolution refuses an item that is no longer waiting with
`ReviewStale`, as does an id or action the inbox never offered. Logs carry ids only.
"""

import logging
import re
from collections.abc import Callable, Mapping

from django.core.exceptions import ValidationError
from django.db import transaction

from insights.domain.subscriptions import new_charge_size
from insights.models import Subscription
from ledger.models import FlowKind, Transaction
from ledger.services import review as ledger_review
from ledger.services.review import ReviewStale

logger = logging.getLogger(__name__)

_ITEM_ID = re.compile(r"(txn|sub):([0-9]+)", re.ASCII)


def resolve(item_id: str, action: str, **params: object) -> None:
    """Apply `action` to the inbox item `item_id`.

    Raises `ReviewStale` for an unknown or malformed id, an action that doesn't fit the
    item, or an item already resolved, and `ValidationError` for missing or bad params.
    """
    match = _ITEM_ID.fullmatch(item_id)
    if match is None:
        raise ReviewStale("malformed review item id")
    prefix, pk = match.group(1), int(match.group(2))
    handlers = _TXN_ACTIONS if prefix == "txn" else _SUB_ACTIONS
    handler = handlers.get(action)
    if handler is None:
        raise ReviewStale(f"{prefix} {pk}: no such action")
    handler(pk, params)


def _invalid(field: str, message: str, code: str) -> ValidationError:
    return ValidationError({field: ValidationError(message, code=code)})


def _int(params: Mapping[str, object], name: str) -> int:
    if name not in params:
        raise _invalid(name, "Give an id.", "required")
    value = params[name]
    if not isinstance(value, int) or isinstance(value, bool):
        raise _invalid(name, "An id is a whole number.", "invalid")
    return value


def _only(params: Mapping[str, object], *allowed: str) -> None:
    extra = sorted(set(params) - set(allowed))
    if extra:
        raise ValidationError(
            {name: ValidationError("Not taken by this action.", code="invalid") for name in extra}
        )


def _set_category(pk: int, params: Mapping[str, object]) -> None:
    _only(params, "category_id", "apply_to_similar")
    similar = params.get("apply_to_similar", False)
    if not isinstance(similar, bool):
        raise _invalid("apply_to_similar", "Give true or false.", "invalid")
    ledger_review.set_category(
        pk, _int(params, "category_id"), apply_to_similar=similar, require_pending=True
    )


def _pair_with(pk: int, params: Mapping[str, object]) -> None:
    _only(params, "other_id")
    ledger_review.pair_with(pk, _int(params, "other_id"), require_pending=True)


def _set_kind(pk: int, params: Mapping[str, object]) -> None:
    _only(params, "kind")
    if "kind" not in params:
        raise _invalid("kind", "Give a flow kind.", "required")
    kind = params["kind"]
    if not isinstance(kind, str):
        raise _invalid("kind", "A flow kind is text.", "invalid")
    ledger_review.set_kind(pk, kind, require_pending=True)


def _locked_pending(pk: int) -> Subscription:
    sub = Subscription.objects.select_for_update().filter(id=pk).first()
    if sub is None:
        raise ReviewStale(f"subscription {pk} not found")
    tracked = sub.status in (Subscription.Status.NEW, Subscription.Status.ACTIVE)
    if sub.status != Subscription.Status.NEW and not (sub.price_rise_pending and tracked):
        raise ReviewStale(f"subscription {pk} is not waiting for review")
    return sub


def _accepted_size(sub: Subscription) -> int:
    """The new charge's size for a pending price rise, else the typical amount unchanged."""
    if sub.price_rise_on is None:
        return sub.typical_amount
    charges = [
        (merchant, -amount)
        for merchant, amount in Transaction.objects.filter(
            status=Transaction.Status.BOOKED,
            flow_kind=FlowKind.SPEND,
            amount__lt=0,
            booked_on=sub.price_rise_on,
            currency=sub.currency,
        ).values_list("merchant", "amount")
    ]
    size = new_charge_size(sub.merchant, charges)
    return sub.typical_amount if size is None else size


def _confirm(pk: int, params: Mapping[str, object]) -> None:
    """Mark the series active, accepting the new price if a rise was waiting."""
    _only(params)
    with transaction.atomic():
        sub = _locked_pending(pk)
        if sub.price_rise_pending:
            sub.typical_amount = _accepted_size(sub)
        sub.status = Subscription.Status.ACTIVE
        sub.price_rise_pending = False
        sub.save(update_fields=["status", "price_rise_pending", "typical_amount"])
    logger.info("review: confirm subscription=%s", pk)


def _dismiss(pk: int, params: Mapping[str, object]) -> None:
    """Dismiss the series. Detection never brings a dismissed series back."""
    _only(params)
    with transaction.atomic():
        sub = _locked_pending(pk)
        sub.status = Subscription.Status.DISMISSED
        sub.price_rise_pending = False
        sub.save(update_fields=["status", "price_rise_pending"])
    logger.info("review: dismiss subscription=%s", pk)


Handler = Callable[[int, Mapping[str, object]], None]

_TXN_ACTIONS: dict[str, Handler] = {
    "set_category": _set_category,
    "pair_with": _pair_with,
    "set_kind": _set_kind,
}
_SUB_ACTIONS: dict[str, Handler] = {"confirm": _confirm, "dismiss": _dismiss}
