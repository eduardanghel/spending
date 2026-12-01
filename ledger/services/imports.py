"""Import one statement file: refuse it, or store it and apply it to the ledger (spec S4.2).

Everything a refused file could leave behind (institution, connection, raw record,
accounts) is written in one transaction after every check has passed, so a refusal stores
nothing. Normalising happens afterwards, and only if no sync holds the lock: a running
sync picks the record up instead.
"""

import hashlib
import logging
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime

from django.conf import settings
from django.db import IntegrityError, transaction
from django.db import connection as db_connection
from django.utils import timezone

from connections.connectors.base import AccountInfo
from connections.connectors.files import importer_for
from connections.domain.raw import file_payload
from connections.domain.statements import Statement
from connections.domain.statements import StatementError as StatementError  # re-exported
from connections.models import Account, Connection, ConnectorType, Institution, RawRecord
from connections.services.ingest import raw_hash, upsert_account
from ledger.domain.import_messages import import_error_message as import_error_message
from ledger.models import Transaction
from ledger.pipeline import NormaliseError
from ledger.services.failures import record_connection_ok
from ledger.services.normalise import account_keys, normalise_record, statement_rows
from spending.locks import job_lock

logger = logging.getLogger(__name__)

SYNC_LOCK = "sync"
# Reported on every result, so the admin page and the command always show them.
_ALWAYS_COUNTED = (
    "rows",
    "new",
    "duplicates",
    "too_old",
    "pending_skipped",
    "balances",
    "accounts_created",
)


@dataclass(frozen=True, slots=True)
class ImportResult:
    format: str
    connection_id: int
    record_id: int  # when already_imported, the earlier upload's record
    already_imported: bool
    normalised: bool  # False when the sync lock was busy
    # rows, new, duplicates, too_old, pending_skipped, rejected_<reason>, balances,
    # accounts_created, plus any other count the importer skipped rows under
    counts: Mapping[str, int]
    failed: bool = False  # True when normalising hit an error; the sync will retry the record


def import_statement(
    *,
    filename: str,
    data: bytes,
    connection_id: int | None = None,
    new_institution: str = "",
    now: datetime | None = None,
) -> ImportResult:
    """Import a statement file. Raises `StatementError` with the reason it was refused.

    `connection_id` or `new_institution` names the home for accounts not seen before.
    `now` becomes the record's `fetched_at`, which sets the 12 months of rows kept.
    """
    now = now or timezone.now()
    format = "unknown"
    try:
        if len(data) > settings.IMPORT_MAX_BYTES:
            raise StatementError("too_large")
        importer = importer_for(filename, data)
        format = importer.format
        return _import(importer.parse(data), filename, data, connection_id, new_institution, now)
    except StatementError as exc:
        logger.info("statement import refused: %s format %s size %s", exc, format, len(data))
        raise


def _import(
    statement: Statement,
    filename: str,
    data: bytes,
    connection_id: int | None,
    new_institution: str,
    now: datetime,
) -> ImportResult:
    counts: Counter[str] = Counter(dict.fromkeys(_ALWAYS_COUNTED, 0))
    for account in statement.accounts:
        counts["rows"] += len(account.rows)
        counts.update(account.skipped)
        for rejected in account.rejected:
            counts[f"rejected_{rejected.reason}"] += 1
    rows = statement_rows(statement, now, counts)

    digest = hashlib.sha256(data).hexdigest()
    with transaction.atomic():
        # Uploads of the same bytes run one after the other, whatever their target, so the
        # check below sees a parallel upload's record once that upload commits.
        _lock_file(digest)
        # A file seen before is reported as such wherever it was sent, before the checks
        # on where it can go: refusing it would hide that it's already in.
        earlier = _earlier_upload(digest)
        if earlier is not None:
            result = ImportResult(
                statement.format, earlier.connection_id, earlier.id, True, False, dict(counts)
            )
            _log(result, len(data))
            return result
        connection = _resolve(statement, connection_id, new_institution)
        record = _store(connection, statement, filename, data, now)
        accounts: dict[str, Account] = {}
        for account in statement.accounts:
            info = AccountInfo(account.external_id, account.name, account.currency, account.type)
            if upsert_account(connection, info, counts, keep_renamed=True):
                counts["accounts_created"] += 1
            accounts[account.external_id] = Account.objects.get(
                connection=connection, external_id=account.external_id
            )
        # Keyed against the rows already stored, under the connection's lock, as normalise
        # will key them. Counted before normalising: a key that already exists is a duplicate.
        keys = {
            ext: account_keys(accounts[ext], account_rows) for ext, account_rows in rows.items()
        }
        counts["duplicates"] = _existing(accounts, keys)

    normalised = failed = False
    with job_lock(SYNC_LOCK) as got:
        if got:
            try:
                applied = normalise_record(record.id, today=timezone.localdate(now))
            except NormaliseError:
                # The record is stored; the sync will hit the same bug and stop on it.
                logger.warning("statement import: record %s failed to normalise", record.id)
                applied = None
                failed = True
            if applied is not None:
                normalised = True
                counts["new"] = _existing(accounts, keys) - counts["duplicates"]
                counts["balances"] = applied.get("balances", 0)
    if not failed and not any(name.startswith("rejected_") for name in counts):
        # With rejected rows, normalising marks the connection failed instead, as for
        # BankSync, and that must not be cleared here.
        record_connection_ok(connection.id, now)

    result = ImportResult(
        statement.format, connection.id, record.id, False, normalised, dict(counts), failed
    )
    _log(result, len(data))
    return result


def _existing(accounts: Mapping[str, Account], keys: Mapping[str, list[str]]) -> int:
    """How many distinct row keys of the statement are already transactions on their account."""
    return sum(
        Transaction.objects.filter(account=accounts[external_id], dedupe_hash__in=row_keys)
        .values("dedupe_hash")
        .distinct()
        .count()
        for external_id, row_keys in keys.items()
    )


def _lock_file(digest: str) -> None:
    """Hold a lock on this SHA-256 until the transaction ends, waiting for any holder."""
    with db_connection.cursor() as cur:
        cur.execute("select pg_advisory_xact_lock(hashtextextended('import:' || %s, 0))", [digest])


def _earlier_upload(digest: str) -> RawRecord | None:
    """The first stored upload of a file with this SHA-256, on any connection."""
    return (
        RawRecord.objects.filter(kind=RawRecord.Kind.FILE, content_hash=digest)
        .order_by("id")
        .only("id", "connection_id")
        .first()
    )


def _resolve(statement: Statement, connection_id: int | None, new_institution: str) -> Connection:
    """The file-import connection the statement's accounts belong to, created if asked.

    The connection row is locked, so two uploads to it run one after the other.
    """
    if connection_id is not None and new_institution:
        raise StatementError("account_conflict", "two_homes")
    external_ids = [account.external_id for account in statement.accounts]
    homes = set(
        Account.objects.filter(external_id__in=external_ids).values_list("connection_id", flat=True)
    )
    if len(homes) > 1:
        raise StatementError("account_conflict", "other_connection")
    if homes:
        (home,) = homes
        if new_institution or connection_id not in (None, home):
            raise StatementError("account_conflict", "other_connection")
        return _file_connection(home)
    if connection_id is not None:
        return _file_connection(connection_id)
    if not new_institution:
        raise StatementError("unknown_account")
    if len(new_institution) > Institution._meta.get_field("name").max_length:  # type: ignore[operator]
        raise StatementError("account_conflict", "name_too_long")
    try:
        # A savepoint, so a taken name (names are unique) refuses instead of breaking the
        # outer transaction. Eddie picks that institution's connection instead.
        with transaction.atomic():
            institution = Institution.objects.create(
                name=new_institution, connector_type=ConnectorType.FILE
            )
    except IntegrityError:
        raise StatementError("account_conflict", "name_taken") from None
    return Connection.objects.create(institution=institution, status=Connection.Status.ACTIVE)


def _file_connection(connection_id: int) -> Connection:
    connection = (
        Connection.objects.select_for_update(of=("self",))
        .select_related("institution")
        .filter(id=connection_id)
        .first()
    )
    if connection is None:
        raise StatementError("account_conflict", "no_connection")
    if connection.institution.connector_type != ConnectorType.FILE:
        raise StatementError("account_conflict", "not_file")
    if connection.status == Connection.Status.REVOKED:
        raise StatementError("account_conflict", "revoked")
    return connection


def _store(
    connection: Connection, statement: Statement, filename: str, data: bytes, now: datetime
) -> RawRecord:
    payload = file_payload(
        format=statement.format,
        filename=filename,
        data=data,
        since=min(account.since for account in statement.accounts),
        until=max(account.until for account in statement.accounts),
    )
    return RawRecord.objects.create(
        connection=connection,
        kind=RawRecord.Kind.FILE,
        payload=payload,
        fetched_at=now,
        account_external_id="",
        content_hash=payload["sha256"],
        hash=raw_hash("", payload["sha256"], now),
    )


def _log(result: ImportResult, size: int) -> None:
    counts = " ".join(f"{name}={value}" for name, value in sorted(result.counts.items()))
    logger.info(
        "statement import: format %s size %s connection %s record %s already_imported %s "
        "normalised %s %s",
        result.format,
        size,
        result.connection_id,
        result.record_id,
        result.already_imported,
        result.normalised,
        counts,
    )
