"""Find and remove the extra rows MT940 files normalised before #210 left in the ledger.

Before #210 the MT940 importer kept every copy of an entry that overlapping statements in
one file share, so a shared entry was booked once per copy. Dropping a copy can also shift
the occurrence of a later row with the same date, amount and description and no reference,
so its old content key is no longer produced either.

Ruling: the extras are found by comparing keys, not by guessing at row content. A key
that the pre-#210 read of a connection's MT940 files produced, and that no file of the
connection produces now, is a row normalise will never touch again. If that is wrong,
rows are missed, never wrongly removed.

The cleanup inherits #210's rule: in one file, an entry with the same reference, date,
amount and description in two overlapping statements is one booking. So a stored row of
that shape counts as a copy and is removed, even if the bank really booked it twice.

An extra that carries any of Eddie's manual edits (a manual transfer pair or refund link
on either side, a manual category, a locked flow kind or trip) is held, never deleted:
which copy is "extra" depends only on keys, not on which row he worked on, so deleting
it would silently drop his decision. Held rows are reported for him to resolve by hand.

Deleting rows can't be undone, so the command only reports unless told to apply, and
logs carry ids and counts only.
"""

import logging
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace

from django.db import transaction
from django.db.models import Q

from connections.connectors.files import importer_named
from connections.connectors.files.mt940 import FORMAT, parse_keeping_copies
from connections.domain.banksync import NormalisedTransaction
from connections.domain.raw import file_bytes
from connections.domain.statements import StatementError
from connections.models import Account, ConnectorType, RawRecord
from ledger.locking import DEBITS_FIRST
from ledger.models import RefundLink, Transaction, TransferPair
from ledger.pipeline import StageContext
from ledger.services.flow import classify_window
from ledger.services.imports import SYNC_LOCK
from ledger.services.normalise import account_keys, row_key, statement_rows
from ledger.services.refunds import link_window
from ledger.services.transfers import match_window
from spending.locks import job_lock

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class ConnectionCopies:
    """One file connection holding MT940 files, and the extra rows found on it."""

    connection_id: int
    files: int  # its MT940 file records
    ids: tuple[int, ...]  # the extra rows to remove, by Transaction id
    held: tuple[int, ...] = ()  # extras kept because they carry manual edits
    unreadable: bool = False  # a file no longer parses, so the connection was skipped


@dataclass(frozen=True, slots=True)
class CopiesReport:
    connections: tuple[ConnectionCopies, ...]

    @property
    def ids(self) -> list[int]:
        return [txn_id for found in self.connections for txn_id in found.ids]

    @property
    def total(self) -> int:
        return len(self.ids)

    @property
    def held(self) -> int:
        return sum(len(found.held) for found in self.connections)

    @property
    def unreadable(self) -> int:
        return sum(found.unreadable for found in self.connections)


@dataclass(frozen=True, slots=True)
class RemovedCopies:
    counts: Mapping[str, int]  # transactions, transfer_pairs, refund_links deleted
    transfers: Mapping[str, int]  # the transfers stage's counts, empty if it didn't run
    flow_kind: Mapping[str, int]  # the flow kind stage's counts, empty if it didn't run
    refunds: Mapping[str, int]  # the refunds stage's counts, empty if it didn't run


class _Unreadable(Exception):
    pass


_BY_HAND = TransferPair.Method.MANUAL
# A row carrying any of Eddie's manual edits.
_MANUAL = (
    Q(transfer_out__method=_BY_HAND)
    | Q(transfer_in__method=_BY_HAND)
    | Q(refund_of__method=_BY_HAND)
    | Q(refunds__method=_BY_HAND)
    | Q(category_source=Transaction.CategorySource.MANUAL)
    | Q(flow_kind_locked=True)
    | Q(trip_locked=True)
)


def find_copies(connection_ids: Sequence[int] = ()) -> CopiesReport:
    """The extra rows on each file connection holding an MT940 file, or on the ones named."""
    records = RawRecord.objects.filter(
        kind=RawRecord.Kind.FILE,
        connection__institution__connector_type=ConnectorType.FILE,
    )
    mt940 = records.filter(payload__format=FORMAT)
    if connection_ids:
        mt940 = mt940.filter(connection_id__in=connection_ids)
    found = []
    for connection_id in sorted(set(mt940.values_list("connection_id", flat=True))):
        files = list(records.filter(connection_id=connection_id).order_by("fetched_at", "id"))
        count = sum(record.payload.get("format") == FORMAT for record in files)
        try:
            extras = _extras(files)
        except _Unreadable:
            logger.warning(
                "mt940 copies: connection %s has a file that no longer parses", connection_id
            )
            found.append(ConnectionCopies(connection_id, count, (), unreadable=True))
            continue
        manual = Transaction.objects.filter(_MANUAL, id__in=extras)
        held = set(manual.values_list("id", flat=True))
        ids = tuple(txn_id for txn_id in extras if txn_id not in held)
        logger.info(
            "mt940 copies: connection %s has %s extra rows, %s held",
            connection_id,
            len(ids),
            len(held),
        )
        found.append(ConnectionCopies(connection_id, count, ids, tuple(sorted(held))))
    return CopiesReport(tuple(found))


def _extras(files: list[RawRecord]) -> list[int]:
    """The ids of the rows the connection's MT940 files booked before #210 under a key
    none of its files gives now. Raises `_Unreadable` if any file no longer parses."""
    accounts = {
        account.external_id: account
        for account in Account.objects.filter(connection_id=files[0].connection_id)
    }
    current: dict[str, set[str]] = {}
    old: dict[str, set[str]] = {}
    for record in files:
        try:
            data = file_bytes(record.payload)
            statement = importer_named(str(record.payload.get("format"))).parse(data)
        except (KeyError, ValueError, StatementError):
            raise _Unreadable from None
        for external_id, rows in statement_rows(statement, record.fetched_at, Counter()).items():
            if external_id in accounts:
                produced = account_keys(accounts[external_id], rows)
                current.setdefault(external_id, set()).update(produced)
        if record.payload.get("format") != FORMAT:
            continue
        try:
            before = parse_keeping_copies(data)
        except StatementError:
            raise _Unreadable from None
        for external_id, rows in statement_rows(before, record.fetched_at, Counter()).items():
            old.setdefault(external_id, set()).update(_old_keys(rows))
    ids: list[int] = []
    for external_id, keys in old.items():
        stale = keys - current.get(external_id, set())
        if external_id not in accounts or not stale:
            continue
        extras = Transaction.objects.filter(account=accounts[external_id], dedupe_hash__in=stale)
        ids += extras.order_by("id").values_list("id", flat=True)
    return ids


def _old_keys(rows: list[NormalisedTransaction]) -> set[str]:
    """Every key the pre-#210 normaliser could have given these rows: each row's content
    key at its occurrence then and, for a row with a reference, its reference key."""
    keys = set()
    for row in rows:
        keys.add(row_key(replace(row, external_id=None)))
        if row.reference:
            keys.add(row_key(replace(row, external_id=row.reference)))
    return keys


def remove_copies(report: CopiesReport) -> RemovedCopies:
    """Delete the report's rows, with their transfer pairs and refund links, then run the
    transfers, flow kind and refunds stages again over the days they touched. Held rows,
    and any row given a manual edit since the report, are never deleted.

    The stages run unscoped: a removed copy's partner leg may sit on another connection,
    and it must be paired again with the row that survives. The days include those of
    refunds linked to a removed copy, so each is linked again to the purchase that stays.
    """
    counts = {"transactions": 0, "transfer_pairs": 0, "refund_links": 0}
    with transaction.atomic():
        # Held rows are never in `ids`; the check again covers an edit made since the report.
        # The rows are locked first, debits first (`ledger.locking`), so a pair or link the
        # admin adds to one waits for the delete, or committed before it and is seen here.
        locked = Transaction.objects.select_for_update().filter(id__in=report.ids)
        candidates = list(locked.order_by(*DEBITS_FIRST).values_list("id", flat=True))
        manual = Transaction.objects.filter(_MANUAL, id__in=candidates)
        held = set(manual.values_list("id", flat=True))
        rows = Transaction.objects.filter(id__in=[i for i in candidates if i not in held])
        refunds = Transaction.objects.filter(refund_of__original_txn__in=rows)
        days = [*rows.values_list("booked_on", flat=True)]
        days += refunds.values_list("booked_on", flat=True)
        if not days:
            return RemovedCopies(counts, {}, {}, {})
        _, deleted = rows.delete()
        counts["transactions"] = deleted.get(Transaction._meta.label, 0)
        counts["transfer_pairs"] = deleted.get(TransferPair._meta.label, 0)
        counts["refund_links"] = deleted.get(RefundLink._meta.label, 0)
        # In the sync's order. Each stage reaches past the window where it must.
        ctx = StageContext(since=min(days), until=max(days))
        transfers = match_window(ctx).counts
        flow_kind = classify_window(ctx).counts
        relinked = link_window(ctx).counts
    logger.info(
        "mt940 copies: removed %s rows, %s transfer pairs, %s refund links",
        counts["transactions"],
        counts["transfer_pairs"],
        counts["refund_links"],
    )
    return RemovedCopies(counts, dict(transfers), dict(flow_kind), dict(relinked))


def clean_copies(connection_ids: Sequence[int] = ()) -> tuple[CopiesReport, RemovedCopies] | None:
    """Find the extra rows and remove them, holding the sync lock so no import or sync
    writes rows in between. None, with nothing changed, if a sync holds the lock."""
    with job_lock(SYNC_LOCK) as got:
        if not got:
            return None
        report = find_copies(connection_ids)
        return report, remove_copies(report)
