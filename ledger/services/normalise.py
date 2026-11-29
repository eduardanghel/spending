"""Turn stored BankSync transaction windows into `Transaction` rows (spec S4.4 steps 1-6).

Each window record is handled in fetch order inside its own transaction, so re-running a
range of records always ends in the state of the newest read.
"""

import logging
from collections import Counter
from datetime import date

from django.db import transaction
from django.db.models import Q, QuerySet
from django.utils import timezone

from connections.domain.banksync import NormalisedTransaction, ParsedWindow, parse_window
from connections.models import Account, RawRecord
from ledger.domain.country import country_code
from ledger.domain.dedupe import dedupe_hash
from ledger.domain.merchant import merchant_name
from ledger.models import Transaction, TransferPair
from ledger.pipeline import NormaliseError, StageContext, StageResult
from ledger.services.failures import record_connection_failure

logger = logging.getLogger(__name__)

NAME = "normalise"
# The columns this stage owns. Derived columns (flow_kind, category, trip, review) never.
_UPDATE_FIELDS = [
    "external_id",
    "booked_on",
    "amount",
    "currency",
    "description",
    "merchant",
    "country",
    "status",
    "flow_hint",
]
_ALWAYS_COUNTED = ("records", "upserted", "changed", "pending_replaced", "pending_swept")


def normalise(ctx: StageContext, *, today: date) -> StageResult:
    counts: Counter[str] = Counter(dict.fromkeys(_ALWAYS_COUNTED, 0))
    failed: set[tuple[int, str]] = set()
    for record_id in _record_ids(ctx):
        with transaction.atomic():
            record = RawRecord.objects.get(id=record_id)
            reasons = _normalise_record(record, counts)
        counts["records"] += 1
        # Outside the record's transaction, and as soon as it's seen, so a later bad
        # record that stops the run can't lose the failure of one already marked done.
        for reason in reasons:
            if (record.connection_id, reason) not in failed:
                failed.add((record.connection_id, reason))
                record_connection_failure(record.connection_id, f"normalise:{reason}", today=today)
    return StageResult(NAME, ok=not failed, counts=dict(counts))


def _record_ids(ctx: StageContext) -> list[int]:
    qs = RawRecord.objects.filter(kind=RawRecord.Kind.TRANSACTIONS)
    if ctx.since is None:
        qs = qs.filter(normalised_at__isnull=True)
    else:
        # ISO dates compare correctly as strings.
        qs = qs.filter(payload__to__gte=ctx.since.isoformat())
    if ctx.connection_ids:
        qs = qs.filter(connection_id__in=ctx.connection_ids)
    return list(qs.order_by("fetched_at", "id").values_list("id", flat=True))


def _normalise_record(record: RawRecord, counts: Counter[str]) -> list[str]:
    """Apply one window. Returns its distinct rejection reasons, in the order first seen."""
    try:
        window = parse_window(record.payload)
    except ValueError:
        raise NormaliseError(f"raw record {record.id} has a malformed envelope") from None

    reasons: list[str] = []
    for rejected in window.rejected:
        logger.warning(
            "raw record %s row %s rejected: %s", record.id, rejected.index, rejected.reason
        )
        counts[f"rejected_{rejected.reason}"] += 1
        if rejected.reason not in reasons:
            reasons.append(rejected.reason)

    account = Account.objects.filter(
        connection_id=record.connection_id, external_id=window.account_external_id
    ).first()
    if account is None:
        logger.warning(
            "raw record %s has no account on connection %s", record.id, record.connection_id
        )
        counts["no_account"] += 1
    else:
        _apply(record, window, account, counts)

    record.normalised_at = timezone.now()
    record.save(update_fields=["normalised_at"])
    return reasons


def _apply(record: RawRecord, window: ParsedWindow, account: Account, counts: Counter[str]) -> None:
    # A row repeated in one read (a page boundary shifting mid-fetch) keeps its last copy;
    # Postgres can't upsert the same key twice in one statement.
    by_id = {row.external_id: row for row in window.rows}
    if duplicates := len(window.rows) - len(by_id):
        counts["duplicate_ids"] += duplicates
    # A booked row pointing at another id replaces that pending row (spec S4.4 step 3).
    # One pointing at its own id is the same row flipping status, which the upsert handles.
    linked = {
        r.pending_of
        for r in by_id.values()
        if not r.pending and r.pending_of and r.pending_of != r.external_id
    }
    # The pending twin listed in this same read is never created, so the payment isn't
    # counted twice. Only pending rows go: a booked row with a linked id is a status flip.
    twins = {ext for ext in linked if ext in by_id and by_id[ext].pending}
    for ext in twins:
        del by_id[ext]
    rows = list(by_id.values())
    txns = [_transaction(account, row) for row in rows]

    _clear_changed(account, txns, counts)
    Transaction.objects.bulk_create(
        txns,
        update_conflicts=True,
        unique_fields=["account", "dedupe_hash"],
        update_fields=_UPDATE_FIELDS,
    )
    counts["upserted"] += len(txns)

    pending = Transaction.objects.filter(account=account, status=Transaction.Status.PENDING)
    # Ids still in this read were just upserted as booked rows, so they're never deleted.
    if stale := linked - by_id.keys():
        replaced = pending.filter(external_id__in=stale)
        gone = set(replaced.values_list("external_id", flat=True))
        _delete(replaced)
        counts["pending_replaced"] += len(gone | twins)
    if window.rejected:
        # A rejected pending row would look vanished, so this read can't prove anything gone.
        counts["sweep_skipped"] += 1
    else:
        vanished = pending.filter(booked_on__range=(window.since, window.until)).exclude(
            external_id__in=by_id.keys()
        )
        counts["pending_swept"] += _delete(vanished)


def _transaction(account: Account, row: NormalisedTransaction) -> Transaction:
    return Transaction(
        account=account,
        external_id=row.external_id,
        dedupe_hash=dedupe_hash(
            external_id=row.external_id,
            booked_on=row.booked_on,
            amount=row.amount,
            currency=row.currency,
            description=row.description,
        ),
        booked_on=row.booked_on,
        amount=row.amount,
        currency=row.currency,
        description=row.description,
        # Both as the provider sent them, blank when it sent nothing (architecture 4a).
        merchant=merchant_name(row.merchant_raw),
        country=country_code(row.location),
        status=Transaction.Status.PENDING if row.pending else Transaction.Status.BOOKED,
        flow_hint=row.flow_hint,
    )


def _clear_changed(account: Account, txns: list[Transaction], counts: Counter[str]) -> None:
    """Undo FX and auto pairing on rows whose amount, currency or date is about to change.

    It runs before the upsert: an amount changing under a set `amount_reporting` would
    break the reporting-currency check constraints. Locked rows too, because a stale
    converted amount is a wrong total.
    """
    incoming = {t.dedupe_hash: t for t in txns}
    existing = Transaction.objects.filter(account=account, dedupe_hash__in=incoming).values_list(
        "id", "dedupe_hash", "amount", "currency", "booked_on"
    )
    changed = [
        pk
        for pk, key, amount, currency, booked_on in existing
        if (amount, currency, booked_on)
        != (incoming[key].amount, incoming[key].currency, incoming[key].booked_on)
    ]
    if not changed:
        return
    Transaction.objects.filter(id__in=changed).update(
        amount_reporting=None, reporting_currency="", fx_rate=None, fx_source=""
    )
    TransferPair.objects.filter(
        Q(out_txn_id__in=changed) | Q(in_txn_id__in=changed),
        method=TransferPair.Method.AUTO,
    ).delete()
    counts["changed"] += len(changed)


def _delete(qs: QuerySet[Transaction]) -> int:
    _, per_model = qs.delete()
    return per_model.get(Transaction._meta.label, 0)
