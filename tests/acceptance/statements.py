"""Statement imports into a throwaway file institution, deleted afterwards.

The acceptance suite sets Django up in a fixture, after this module is imported, so
Django models and services are only imported inside functions.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from tests.acceptance.scenario import LOCK_WAIT_SECONDS

if TYPE_CHECKING:
    from django.db.models import QuerySet

STATEMENTS_DIR = Path(__file__).parent / "fixtures" / "statements"
# Every throwaway institution's name starts with this, so a killed run's can be found.
INSTITUTION_PREFIX = "acceptance-"
# The records' fetched_at, so the October 2026 fixtures never age out of the 12 months kept.
NOW = datetime(2026, 11, 15, 12, tzinfo=UTC)
# A staging sync holds the sync lock for 15 to 100 seconds, so wait up to about four
# minutes for it to free, well inside the acceptance job's 15-minute timeout.
SYNC_LOCK_ATTEMPTS = 25
SYNC_LOCK_PAUSE_SECONDS = 10
# The start of the message `mt940_copies --apply` refuses with while a sync holds the lock.
SYNC_LOCKED = "a sync holds the sync lock"


def retry_while_sync_locked[T](command: Callable[[], T]) -> T:
    """Run a command that refuses while a sync holds the sync lock, waiting for it to free.

    Only that refusal is retried. Any other error, from the command or not, is raised at once.
    """
    from django.core.management.base import CommandError

    for attempt in range(SYNC_LOCK_ATTEMPTS):
        try:
            return command()
        except CommandError as exc:
            if not str(exc).startswith(SYNC_LOCKED):
                raise
        if attempt < SYNC_LOCK_ATTEMPTS - 1:
            time.sleep(SYNC_LOCK_PAUSE_SECONDS)
    pytest.fail(
        f"a sync held the sync lock through {SYNC_LOCK_ATTEMPTS} attempts "
        f"{SYNC_LOCK_PAUSE_SECONDS}s apart"
    )


def statement_account_ids(filename: str, data: bytes) -> list[str]:
    """The account keys a statement file's accounts get, from its own importer."""
    from connections.connectors.files import importer_for

    return [account.external_id for account in importer_for(filename, data).parse(data).accounts]


def plant_pre_210_rows(record_id: int) -> list[int]:
    """Book the rows the normaliser before #210 would have added for a stored MT940 record,
    and return their ids.

    That normaliser read the file keeping every copy overlapping statements share. Its
    rows are keyed against what is stored, as normalise keys them, and each key not yet
    stored becomes a booked row with normalise's own columns only.
    """
    from collections import Counter
    from dataclasses import replace

    from connections.connectors.files.mt940 import parse_keeping_copies
    from connections.domain.raw import file_bytes
    from connections.models import Account, RawRecord
    from ledger.domain.dedupe import dedupe_hash
    from ledger.models import Transaction
    from ledger.services.normalise import _transaction, account_keys, statement_rows

    record = RawRecord.objects.get(id=record_id)
    statement = parse_keeping_copies(file_bytes(record.payload))
    planted: list[Transaction] = []
    for external_id, rows in statement_rows(statement, record.fetched_at, Counter()).items():
        account = Account.objects.get(connection_id=record.connection_id, external_id=external_id)
        keys = account_keys(account, rows)
        seen = set(
            Transaction.objects.filter(account=account, dedupe_hash__in=keys).values_list(
                "dedupe_hash", flat=True
            )
        )
        new = []
        for row, key in zip(rows, keys, strict=True):
            if key in seen:
                continue
            seen.add(key)
            by_reference = row.reference and key == dedupe_hash(
                external_id=row.reference,
                booked_on=row.booked_on,
                amount=row.amount,
                currency=row.currency,
                description=row.description,
            )
            keyed = replace(row, external_id=row.reference if by_reference else None)
            new.append(_transaction(account, keyed))
        planted += Transaction.objects.bulk_create(new)
    return [txn.id for txn in planted]


def _rows(institution_ids: Sequence[int]) -> dict[str, QuerySet[Any]]:
    """Every row a throwaway import can leave behind, in the order they must be deleted."""
    from django.db.models import Q

    from connections.models import Account, BalanceSnapshot, Connection, Institution, RawRecord
    from ledger.models import RefundLink, Transaction, TransferPair
    from notify.models import Notification

    connections = Connection.objects.filter(institution_id__in=institution_ids)
    connection_ids = list(connections.values_list("id", flat=True))
    txns = Transaction.objects.filter(account__connection_id__in=connection_ids)
    notes = Q(pk__in=[])
    for cid in connection_ids:
        notes |= Q(dedupe_key__startswith=f"sync_issue:{cid}:")
    return {
        "transfer_pairs": TransferPair.objects.filter(Q(out_txn__in=txns) | Q(in_txn__in=txns)),
        "refund_links": RefundLink.objects.filter(
            Q(refund_txn__in=txns) | Q(original_txn__in=txns)
        ),
        "transactions": txns,
        "snapshots": BalanceSnapshot.objects.filter(account__connection_id__in=connection_ids),
        "raw_records": RawRecord.objects.filter(connection_id__in=connection_ids),
        "notifications": Notification.objects.filter(notes),
        "accounts": Account.objects.filter(connection_id__in=connection_ids),
        "connections": connections,
        "institutions": Institution.objects.filter(id__in=institution_ids),
    }


def _delete(institution_ids: Sequence[int]) -> None:
    for rows in _rows(institution_ids).values():
        rows.delete()


def _delete_stale_imports(account_ids: Sequence[str]) -> None:
    """Delete what a killed earlier run left: throwaway file institutions holding these accounts.

    The fixtures' account keys are the same on every run, so a leftover would refuse the
    next run's import as `account_conflict`.
    """
    from connections.models import Account, ConnectorType

    stale = Account.objects.filter(
        external_id__in=account_ids,
        connection__institution__connector_type=ConnectorType.FILE,
        connection__institution__name__startswith=INSTITUTION_PREFIX,
    )
    _delete(list(stale.values_list("connection__institution_id", flat=True).distinct()))


@dataclass(frozen=True, slots=True)
class Throwaway:
    institution: str  # the name to pass as `new_institution`

    def rows(self) -> dict[str, QuerySet[Any]]:
        from connections.models import Institution

        ids = list(Institution.objects.filter(name=self.institution).values_list("id", flat=True))
        return _rows(ids)

    def leftovers(self) -> dict[str, int]:
        counts = {name: qs.count() for name, qs in self.rows().items()}
        return {name: n for name, n in counts.items() if n}


@contextmanager
def throwaway_import(account_ids: Sequence[str]) -> Iterator[Throwaway]:
    """A fresh institution name to import into, under the sync lock; its rows go on exit.

    The lock keeps a scheduled sync from running its stages over the rows mid-test. The
    import service, called from this process, tries the same lock on the same database
    session, which Postgres grants again, so its inline normalise still runs. An import
    through the API runs in another process and session, so it can't take the lock: it
    skips normalising and returns `normalised: false`.
    """
    from spending.locks import job_lock

    throwaway = Throwaway(f"{INSTITUTION_PREFIX}{uuid.uuid4().hex}")
    with job_lock("sync", wait_seconds=LOCK_WAIT_SECONDS) as got:
        if not got:
            pytest.fail(
                f"another sync held the job lock for {LOCK_WAIT_SECONDS}s; the import "
                "check can't run alongside it"
            )
        try:
            _delete_stale_imports(account_ids)
            yield throwaway
        finally:
            # By name, so an institution the import created is found even if the test
            # failed before it learnt the connection id.
            for rows in throwaway.rows().values():
                rows.delete()
