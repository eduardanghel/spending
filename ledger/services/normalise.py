"""Turn stored transaction windows and statement files into `Transaction` rows (spec
S4.4 steps 1-6, S4.2 "Normalise").

Each record is handled in fetch order inside its own transaction, with its raw row locked,
so re-running a range of records always ends in the state of the newest read and an
inline import and a sync never apply the same record at once.
"""

import logging
from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any

from django.db import transaction
from django.db.models import Q, QuerySet
from django.utils import timezone

from connections.connectors.files import importer_named
from connections.domain.banksync import NormalisedTransaction, ParsedWindow, parse_window
from connections.domain.raw import file_bytes
from connections.domain.statements import (
    Statement,
    StatementAccount,
    StatementBalance,
    StatementError,
    normalise_description,
    occurrences,
)
from connections.domain.windows import backfill_target
from connections.models import Account, ConnectorType, RawRecord
from ledger.domain.country import country_code
from ledger.domain.dedupe import dedupe_hash, keyed_by_reference, reference_keys
from ledger.domain.merchant import merchant_name
from ledger.locking import DEBITS_FIRST
from ledger.models import Transaction, TransferPair
from ledger.pipeline import NormaliseError, StageContext, StageResult
from ledger.services.failures import record_connection_failure
from ledger.services.snapshots import write_snapshot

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
    "value_on",
    "original_amount",
    "original_currency",
]
_ALWAYS_COUNTED = ("records", "upserted", "changed", "pending_replaced", "pending_swept")
# How each connector type's transaction windows are parsed. File imports have none: their
# records are `kind="file"`.
_WINDOW_PARSERS: Mapping[str, Callable[[Mapping[str, Any]], ParsedWindow]] = {
    ConnectorType.BANKSYNC: parse_window,
}


@dataclass(frozen=True, slots=True)
class _Unit:
    """One account's share of a record: its window, and a closing balance if it has one."""

    window: ParsedWindow
    closing: StatementBalance | None = None


def normalise(ctx: StageContext, *, today: date) -> StageResult:
    counts: Counter[str] = Counter(dict.fromkeys(_ALWAYS_COUNTED, 0))
    failed: set[tuple[int, str]] = set()
    for record_id in _record_ids(ctx):
        applied = _locked_apply(record_id, counts, again=ctx.since is not None)
        if applied is None:
            continue  # an inline import applied it after it was listed
        connection_id, reasons = applied
        counts["records"] += 1
        # Outside the record's transaction, and as soon as it's seen, so a later bad
        # record that stops the run can't lose the failure of one already marked done.
        for reason in reasons:
            if (connection_id, reason) not in failed:
                failed.add((connection_id, reason))
                record_connection_failure(connection_id, f"normalise:{reason}", today=today)
    return StageResult(NAME, ok=not failed, counts=dict(counts))


def normalise_record(record_id: int, *, today: date) -> dict[str, int] | None:
    """Apply one stored record now, as the stage would, unless it is already applied.

    Returns the record's counts, or None if a sync got to it first. Rejected rows mark
    its connection failed, as the stage does.
    """
    counts: Counter[str] = Counter()
    applied = _locked_apply(record_id, counts, again=False)
    if applied is None:
        return None
    connection_id, reasons = applied
    for reason in reasons:
        record_connection_failure(connection_id, f"normalise:{reason}", today=today)
    return dict(counts)


def _locked_apply(
    record_id: int, counts: Counter[str], *, again: bool
) -> tuple[int, list[str]] | None:
    """Apply one record with its raw row locked. None if it was already applied and
    `again` is False. Else its connection id and distinct rejection reasons."""
    with transaction.atomic():
        record = (
            RawRecord.objects.select_for_update(of=("self",))
            .select_related("connection__institution")
            .get(id=record_id)
        )
        if not again and record.normalised_at is not None:
            return None
        return record.connection_id, _normalise_record(record, counts)


def _record_ids(ctx: StageContext) -> list[int]:
    qs = RawRecord.objects.filter(kind__in=(RawRecord.Kind.TRANSACTIONS, RawRecord.Kind.FILE))
    if ctx.since is None:
        qs = qs.filter(normalised_at__isnull=True)
    else:
        # ISO dates compare correctly as strings.
        qs = qs.filter(payload__to__gte=ctx.since.isoformat())
    if ctx.connection_ids:
        qs = qs.filter(connection_id__in=ctx.connection_ids)
    ids = list(qs.order_by("fetched_at", "id").values_list("id", flat=True))
    if ctx.since is None:
        return ids
    return _with_shared_references(ids)


# A bank reference on one account: (connection id, account external id, reference).
type _Reference = tuple[int, str, str]


def _with_shared_references(ids: list[int]) -> list[int]:
    """`ids` and every other statement file that shares a bank reference with them, in
    fetch order, following shared references from file to file.

    Which key a row with a reference gets depends on every file holding that reference
    (`keyed_by_reference`). A re-normalise from a date that applies a later file without
    the earlier one could miss a stored row whose content a parser fix changed, and book
    it a second time. Applying them all ends where a full re-normalise does.
    """
    files = RawRecord.objects.filter(kind=RawRecord.Kind.FILE)
    connections = files.filter(id__in=ids).values_list("connection_id", flat=True)
    others = files.filter(connection_id__in=connections).exclude(id__in=ids)
    pending = {record.id: _references(record) for record in others}
    if not pending:
        return ids
    selected = set(ids)
    reached: set[_Reference] = set()
    for record in files.filter(id__in=ids):
        reached |= _references(record)
    while linked := [rid for rid, refs in pending.items() if refs & reached]:
        for rid in linked:
            reached |= pending.pop(rid)
            selected.add(rid)
    ordered = RawRecord.objects.filter(id__in=selected).order_by("fetched_at", "id")
    return list(ordered.values_list("id", flat=True))


def _references(record: RawRecord) -> set[_Reference]:
    """The bank references a statement file's rows carry. None if it no longer parses:
    applying it raises then, so whether it is reached doesn't matter."""
    try:
        statement = _statement(record)
    except NormaliseError:
        return set()
    return {
        (record.connection_id, account.external_id, row.reference)
        for account in statement.accounts
        for row in account.rows
        if row.reference
    }


def _normalise_record(record: RawRecord, counts: Counter[str]) -> list[str]:
    """Apply one record. Returns its distinct rejection reasons, in the order first seen."""
    if record.kind == RawRecord.Kind.FILE:
        units = _file_units(record, counts)
        counts["file_records"] += 1
    else:
        units = [_Unit(_window(record))]

    reasons: list[str] = []
    found: list[tuple[_Unit, Account]] = []
    for unit in units:
        window = unit.window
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
            continue
        found.append((unit, account))

    held = _hold([(account, unit.window.rows) for unit, account in found])
    for unit, account in found:
        _apply(unit.window, account, counts, held)
        if unit.closing is not None:
            closing = unit.closing
            write_snapshot(account, closing.as_of, closing.amount, closing.currency)
            counts["balances"] += 1

    record.normalised_at = timezone.now()
    record.save(update_fields=["normalised_at"])
    return reasons


def _window(record: RawRecord) -> ParsedWindow:
    """A stored transactions window, parsed by its connector type's parser."""
    connector_type = record.connection.institution.connector_type
    parser = _WINDOW_PARSERS.get(connector_type)
    if parser is None:
        raise NormaliseError(
            f"raw record {record.id} is a window from connector type {connector_type!r}"
        )
    try:
        return parser(record.payload)
    except ValueError:
        raise NormaliseError(f"raw record {record.id} has a malformed envelope") from None


def _file_units(record: RawRecord, counts: Counter[str]) -> list[_Unit]:
    return _statement_units(_statement(record), record.fetched_at, counts)


def _statement(record: RawRecord) -> Statement:
    """A stored statement file, parsed again by the importer that accepted it.

    It parsed when it was imported, so a failure now is a bug, not a bad upload.
    """
    format = record.payload.get("format")
    try:
        importer = importer_named(str(format))
        return importer.parse(file_bytes(record.payload))
    except KeyError:
        raise NormaliseError(f"raw record {record.id} has an unknown file format") from None
    except (ValueError, StatementError):
        raise NormaliseError(f"raw record {record.id} has a file that no longer parses") from None


def statement_rows(
    statement: Statement, fetched_at: datetime, counts: Counter[str]
) -> dict[str, list[NormalisedTransaction]]:
    """The rows normalise will apply for each statement account, by the account's external
    id, for a file fetched at `fetched_at`. Rows too old to keep are counted `too_old`."""
    return {
        unit.window.account_external_id: unit.window.rows
        for unit in _statement_units(statement, fetched_at, counts)
    }


def account_keys(account: Account, rows: list[NormalisedTransaction]) -> list[str]:
    """The dedupe keys normalise would give `rows` on `account` now."""
    return [row_key(row) for row in _keyed(account, rows)]


def _statement_units(
    statement: Statement, fetched_at: datetime, counts: Counter[str]
) -> list[_Unit]:
    # The same 12 months a BankSync backfill reaches, from the day the file was imported.
    target = backfill_target(timezone.localdate(fetched_at))
    return [_statement_unit(account, target, counts) for account in statement.accounts]


def _statement_unit(account: StatementAccount, target: date, counts: Counter[str]) -> _Unit:
    rows = []
    # Occurrences count over the whole file, so an overlapping export gives the same keys.
    for row, occurrence in zip(account.rows, occurrences(account.rows), strict=True):
        if row.booked_on < target:
            counts["too_old"] += 1
            continue
        rows.append(
            NormalisedTransaction(
                external_id=row.external_id,
                booked_on=row.booked_on,
                amount=row.amount,
                currency=row.currency,
                description=row.description,
                merchant_raw=row.merchant_raw,
                pending=False,  # files carry posted rows only
                pending_of=None,
                flow_hint=row.flow_hint,
                value_on=row.value_on,
                occurrence=occurrence,
                original_amount=row.original_amount,
                original_currency=row.original_currency,
                reference=row.reference,
            )
        )
    window = ParsedWindow(account.external_id, account.since, account.until, rows, account.rejected)
    return _Unit(window, account.closing)


def _hold(units: list[tuple[Account, list[NormalisedTransaction]]]) -> set[int]:
    """Lock every stored row the record may write or delete, in one statement, debits first
    (`ledger.locking`), and return their ids.

    That is each account's rows with the keys its rows will take, and its pending rows,
    which a booked row may replace or a read may sweep. An update or delete locks rows in
    whatever order it reaches them, which can deadlock against an edit locking the same
    rows in order, so those writes keep to these rows. The upsert can't: a row stored under
    one of its keys after this lock is taken late, and a deadlock would roll back the record.
    """
    if not units:
        return set()
    wanted = Q()
    for account, rows in units:
        keys = account_keys(account, rows)
        wanted |= Q(account=account) & (
            Q(dedupe_hash__in=keys) | Q(status=Transaction.Status.PENDING)
        )
    locked = Transaction.objects.filter(wanted).select_for_update(of=("self",))
    return set(locked.order_by(*DEBITS_FIRST).values_list("id", flat=True))


def _apply(window: ParsedWindow, account: Account, counts: Counter[str], held: set[int]) -> None:
    # A row repeated in one read (a page boundary shifting mid-fetch) keeps its last copy;
    # Postgres can't upsert the same key twice in one statement.
    # Rows without an id (some statement files) can't repeat: `occurrence` keeps their
    # dedupe keys apart.
    keyed = _keyed(account, window.rows)
    with_id = [row for row in keyed if row.external_id]
    without_id = [row for row in keyed if not row.external_id]
    by_id = {row.external_id: row for row in with_id}
    if duplicates := len(with_id) - len(by_id):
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
    rows = [*by_id.values(), *without_id]
    txns = [_transaction(account, row) for row in rows]

    _clear_changed(account, txns, counts, held)
    Transaction.objects.bulk_create(
        txns,
        update_conflicts=True,
        unique_fields=["account", "dedupe_hash"],
        update_fields=_UPDATE_FIELDS,
    )
    counts["upserted"] += len(txns)

    pending = Transaction.objects.filter(
        id__in=held, account=account, status=Transaction.Status.PENDING
    )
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


def _keyed(account: Account, rows: list[NormalisedTransaction]) -> list[NormalisedTransaction]:
    """`rows` with each statement row that has a bank reference keyed as already stored, so
    one booking keeps one key whichever file it comes from (`keyed_by_reference`)."""
    candidates = reference_keys(rows)
    if not candidates:
        return rows
    stored = Transaction.objects.filter(account=account, dedupe_hash__in=candidates)
    bookings = {
        key: (on, amount, currency, normalise_description(description))
        for key, on, amount, currency, description in stored.values_list(
            "dedupe_hash", "booked_on", "amount", "currency", "description"
        )
    }
    return keyed_by_reference(rows, bookings)


def row_key(row: NormalisedTransaction) -> str:
    """The row's `Transaction.dedupe_hash`."""
    return dedupe_hash(
        external_id=row.external_id,
        booked_on=row.booked_on,
        amount=row.amount,
        currency=row.currency,
        description=row.description,
        occurrence=row.occurrence,
    )


def _transaction(account: Account, row: NormalisedTransaction) -> Transaction:
    return Transaction(
        account=account,
        external_id=row.external_id,
        dedupe_hash=row_key(row),
        booked_on=row.booked_on,
        value_on=row.value_on,
        amount=row.amount,
        currency=row.currency,
        description=row.description,
        # Both as the provider sent them, blank when it sent nothing (architecture 4a).
        merchant=merchant_name(row.merchant_raw),
        country=country_code(row.location),
        status=Transaction.Status.PENDING if row.pending else Transaction.Status.BOOKED,
        flow_hint=row.flow_hint,
        original_amount=row.original_amount,
        original_currency=row.original_currency,
    )


def _clear_changed(
    account: Account, txns: list[Transaction], counts: Counter[str], held: set[int]
) -> None:
    """Undo FX and auto pairing on rows whose amount, currency, original or date is about to change.

    It runs before the upsert: an amount changing under a set `amount_reporting` would
    break the reporting-currency check constraints. Locked rows too, because a stale
    converted amount is a wrong total.
    """
    incoming = {t.dedupe_hash: t for t in txns}
    stored = Transaction.objects.filter(id__in=held, account=account, dedupe_hash__in=incoming)
    existing = stored.values_list(
        "id",
        "dedupe_hash",
        "amount",
        "currency",
        "booked_on",
        "original_amount",
        "original_currency",
    )
    changed = [
        pk for pk, key, *values in existing if tuple(values) != _converted_from(incoming[key])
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


def _converted_from(txn: Transaction) -> tuple[Any, ...]:
    """What a stored conversion depends on, in the order `_clear_changed` reads it."""
    return (
        txn.amount,
        txn.currency,
        txn.booked_on,
        txn.original_amount,
        txn.original_currency,
    )


def _delete(qs: QuerySet[Transaction]) -> int:
    _, per_model = qs.delete()
    return per_model.get(Transaction._meta.label, 0)
