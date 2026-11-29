"""Turn stored BankSync balance reads into one `BalanceSnapshot` per account per day.

Reads are handled in fetch order, each in its own transaction, so the newest read of a
local day (`settings.TIME_ZONE`) is the one that's left.
"""

import logging
from collections import Counter
from datetime import date, datetime, time

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from connections.domain.banksync import ParsedBalance, parse_balance
from connections.models import Account, BalanceSnapshot, RawRecord
from ledger.pipeline import StageContext, StageResult
from ledger.services.failures import record_connection_failure

logger = logging.getLogger(__name__)

NAME = "balances"
_OWED = (Account.Type.CARD, Account.Type.LOAN)
_ALWAYS_COUNTED = ("records", "snapshots", "no_amount", "no_account", "rejected_bad_balance")


def snapshot_balances(ctx: StageContext, *, today: date) -> StageResult:
    counts: Counter[str] = Counter(dict.fromkeys(_ALWAYS_COUNTED, 0))
    failed: set[int] = set()
    for record_id in _record_ids(ctx):
        with transaction.atomic():
            record = RawRecord.objects.get(id=record_id)
            bad = _snapshot_record(record, counts)
        counts["records"] += 1
        # Outside the record's transaction, so a later crash can't lose it.
        if bad and record.connection_id not in failed:
            failed.add(record.connection_id)
            record_connection_failure(record.connection_id, "balances:bad_balance", today=today)
    return StageResult(NAME, ok=not failed, counts=dict(counts))


def _record_ids(ctx: StageContext) -> list[int]:
    qs = RawRecord.objects.filter(kind=RawRecord.Kind.BALANCES)
    if ctx.since is None:
        qs = qs.filter(normalised_at__isnull=True)
    else:
        start = timezone.make_aware(datetime.combine(ctx.since, time.min))
        qs = qs.filter(fetched_at__gte=start)
    if ctx.connection_ids:
        qs = qs.filter(connection_id__in=ctx.connection_ids)
    return list(qs.order_by("fetched_at", "id").values_list("id", flat=True))


def _snapshot_record(record: RawRecord, counts: Counter[str]) -> bool:
    """Apply one read. Returns True when it was rejected as malformed."""
    account = Account.objects.filter(
        connection_id=record.connection_id, external_id=record.account_external_id
    ).first()
    bad = False
    if account is None:
        logger.warning(
            "raw record %s has no account on connection %s", record.id, record.connection_id
        )
        counts["no_account"] += 1
    else:
        try:
            parsed = parse_balance(
                record.payload,
                fetched_at=record.fetched_at,
                default_currency=account.currency,
                tz=timezone.get_current_timezone(),
            )
        except ValueError:
            logger.warning("raw record %s rejected: bad_balance", record.id)
            counts["rejected_bad_balance"] += 1
            bad = True
        else:
            if parsed is None:
                counts["no_amount"] += 1
            else:
                _write(account, parsed)
                counts["snapshots"] += 1
    record.normalised_at = timezone.now()
    record.save(update_fields=["normalised_at"])
    return bad


def _write(account: Account, parsed: ParsedBalance) -> None:
    amount = -abs(parsed.amount) if account.type in _OWED else parsed.amount
    reporting = settings.REPORTING_CURRENCY
    existing = BalanceSnapshot.objects.filter(account=account, as_of=parsed.as_of).first()
    converted: tuple[int | None, str] = (None, "")  # the FX stage converts the rest
    if parsed.currency == reporting:
        converted = (amount, reporting)
    elif (
        existing is not None
        and (existing.amount, existing.currency) == (amount, parsed.currency)
        and existing.reporting_currency == reporting
    ):
        # Unchanged read: keep the conversion the FX stage made, unless it was made into
        # a reporting currency that is no longer the setting.
        converted = (existing.amount_reporting, existing.reporting_currency)
    BalanceSnapshot.objects.update_or_create(
        account=account,
        as_of=parsed.as_of,
        defaults={
            "amount": amount,
            "currency": parsed.currency,
            "amount_reporting": converted[0],
            "reporting_currency": converted[1],
        },
    )
