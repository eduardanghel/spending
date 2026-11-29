"""Fetch raw payloads for one connection through its connector and store them.

Each step (the account list, each transaction window, each balance) commits on its own,
so a long backfill keeps what it has fetched when a later step fails. Provider calls run
outside the transactions. Nothing here logs payload contents.
"""

import hashlib
import logging
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta

from django.db import transaction
from django.utils import timezone

from connections.connectors.base import (
    AccountInfo,
    Connector,
    ConnectorError,
    RawPayload,
    SkipAccount,
)
from connections.domain.raw import content_hash, row_count
from connections.domain.windows import backfill_target, plan_windows
from connections.models import Account, Connection, RawRecord

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class IngestOutcome:
    connection_id: int
    counts: dict[str, int]
    error: ConnectorError | None


def _local_day_bounds(moment: datetime) -> tuple[datetime, datetime]:
    """Start and end of the local day (`settings.TIME_ZONE`) that `moment` falls on.

    Returned as bounds so the index range-scans.
    """
    day = timezone.localtime(moment).date()
    start = timezone.make_aware(datetime.combine(day, time.min))
    end = timezone.make_aware(datetime.combine(day + timedelta(days=1), time.min))
    return start, end


def raw_hash(account_external_id: str, digest: str, fetched_at: datetime) -> str:
    """RawRecord.hash: unique per account and read, so a legitimate repeat is never blocked."""
    key = "|".join((account_external_id, digest, fetched_at.isoformat()))
    return hashlib.sha256(key.encode()).hexdigest()


def store_raw(connection: Connection, raw: RawPayload) -> bool:
    """Store a read unless it repeats the newest same-day read. True if stored.

    The comparison is with the newest record of the same kind and account (and, for
    transactions, the same `from`/`to` window) fetched on the same local day. So an
    unchanged read is kept once a day, and A, B, A stores three.
    """
    digest = content_hash(raw.payload)
    day_start, day_end = _local_day_bounds(raw.fetched_at)
    same_day = RawRecord.objects.filter(
        connection=connection,
        kind=raw.kind,
        account_external_id=raw.account_external_id,
        fetched_at__gte=day_start,
        fetched_at__lt=day_end,
    )
    if raw.kind == RawRecord.Kind.TRANSACTIONS and "from" in raw.payload and "to" in raw.payload:
        same_day = same_day.filter(
            **{"payload__from": raw.payload["from"], "payload__to": raw.payload["to"]}
        )
    newest = same_day.order_by("-fetched_at", "-id").values_list("content_hash", flat=True).first()
    if newest == digest:
        return False
    record_hash = raw_hash(raw.account_external_id, digest, raw.fetched_at)
    if RawRecord.objects.filter(connection=connection, kind=raw.kind, hash=record_hash).exists():
        return False  # this exact read (same content, same fetched_at) is already stored
    RawRecord.objects.create(
        connection=connection,
        kind=raw.kind,
        payload=raw.payload,
        fetched_at=raw.fetched_at,
        account_external_id=raw.account_external_id,
        content_hash=digest,
        hash=record_hash,
    )
    return True


def _count_store(counts: Counter[str], connection: Connection, raw: RawPayload) -> None:
    counts["raw_stored" if store_raw(connection, raw) else "raw_unchanged"] += 1


def upsert_account(
    connection: Connection,
    info: AccountInfo,
    counts: Counter[str],
    *,
    keep_renamed: bool = False,
) -> bool:
    """Create or update the connection's account for `info`. True if it was created.

    With `keep_renamed`, a name that no longer matches the one the provider last gave was
    set by hand, and stays.
    """
    account = Account.objects.filter(connection=connection, external_id=info.external_id).first()
    if account is not None:
        # The type and active flag may have been set by hand in the admin: never overwrite.
        renamed = keep_renamed and account.name != account.provider_name
        name = account.name if renamed else info.name
        if (account.name, account.currency, account.provider_name) != (
            name,
            info.currency,
            info.name,
        ):
            account.name, account.currency, account.provider_name = name, info.currency, info.name
            account.save(update_fields=["name", "currency", "provider_name"])
        return False
    if info.type is None:
        logger.warning(
            "connection %s account %s has unknown type %r; created inactive",
            connection.id,
            info.external_id,
            info.raw_type,
        )
        counts["accounts_unknown_type"] += 1
    Account.objects.create(
        connection=connection,
        external_id=info.external_id,
        name=info.name,
        provider_name=info.name,
        currency=info.currency,
        type=info.type or Account.Type.CURRENT,
        is_active=info.type is not None,
    )
    return True


def _has_stored_rows(connection: Connection, account: Account) -> bool:
    """Whether any stored transactions read for this account has at least one row."""
    records = RawRecord.objects.filter(
        connection=connection,
        kind=RawRecord.Kind.TRANSACTIONS,
        account_external_id=account.external_id,
    ).only("payload")
    return any(row_count(record.payload) > 0 for record in records.iterator())


def _ingest_account(
    connection: Connection,
    connector: Connector,
    account: Account,
    *,
    today: date,
    since: date | None,
    counts: Counter[str],
) -> None:
    target = backfill_target(today)
    seen_rows = False
    for window in plan_windows(today=today, history_start=account.history_start, since=since):
        raw = connector.fetch_transactions(account.external_id, window.since, window.until)
        counts["windows"] += 1
        rows = row_count(raw.payload)
        seen_rows = seen_rows or rows > 0
        with transaction.atomic():
            _count_store(counts, connection, raw)
            if not window.backfill:
                continue
            if rows == 0 and (seen_rows or _has_stored_rows(connection, account)):
                # Windows go backwards without gaps, so an empty one after a row has been
                # seen is older than every row: the bank has no more history to give. An
                # account with no rows yet (a quiet savings account) keeps walking.
                account.history_start = target
                account.save(update_fields=["history_start"])
                counts["history_short"] += 1
                break
            account.history_start = window.since
            account.save(update_fields=["history_start"])
    balance = connector.fetch_balance(account.external_id)
    if balance is None:
        counts["no_balance"] += 1
        return
    with transaction.atomic():
        _count_store(counts, connection, balance)


def ingest_connection(
    connection: Connection, connector: Connector, *, today: date, since: date | None
) -> IngestOutcome:
    """Ingest one connection. A ConnectorError stops it and comes back in `error`."""
    counts: Counter[str] = Counter()
    try:
        raw_accounts, infos = connector.list_accounts()
        with transaction.atomic():
            _count_store(counts, connection, raw_accounts)
            for info in infos:
                upsert_account(connection, info, counts)
        counts["accounts"] += len(infos)
        listed = [info.external_id for info in infos]
        accounts = Account.objects.filter(
            connection=connection, external_id__in=listed, is_active=True
        ).order_by("id")
        for account in accounts:
            try:
                _ingest_account(
                    connection, connector, account, today=today, since=since, counts=counts
                )
            except SkipAccount:
                counts["not_ready"] += 1
    except ConnectorError as exc:
        return IngestOutcome(connection.id, dict(counts), exc)
    return IngestOutcome(connection.id, dict(counts), None)
