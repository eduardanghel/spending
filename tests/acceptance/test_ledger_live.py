"""Live ledger checks on staging, after the session's sync. Messages carry ids and counts only."""

from datetime import timedelta

from django.utils import timezone

from tests.acceptance.conftest import (
    NO_BANKS,
    SyncRun,
    accounts_missing_booked_rows,
    live_banksync_accounts,
)


def test_live_rows_have_no_rejections(acceptance_sync: SyncRun) -> None:
    from ledger.models import Transaction

    counts = acceptance_sync.counts("normalise")
    rejected = {k: v for k, v in counts.items() if k.startswith("rejected_")}
    assert not rejected, f"sync {acceptance_sync.id} normalise rejected rows: {rejected}"
    accounts = list(live_banksync_accounts())
    assert accounts, NO_BANKS
    lost = accounts_missing_booked_rows(accounts)
    assert not lost, (
        f"account(s) {lost} have booked rows stored but no transactions after sync "
        f"{acceptance_sync.id}"
    )
    # An account can be empty at the provider, but the live path must produce something.
    assert Transaction.objects.filter(account__in=accounts).exists(), (
        f"no live BankSync account has a transaction after sync {acceptance_sync.id}"
    )


def test_live_pending_rows_have_no_posted_twin(acceptance_sync: SyncRun) -> None:
    from connections.domain.banksync import parse_window
    from connections.models import RawRecord
    from ledger.models import Transaction

    checked = 0
    for account in live_banksync_accounts():
        windows = RawRecord.objects.filter(
            connection_id=account.connection_id,
            kind=RawRecord.Kind.TRANSACTIONS,
            account_external_id=account.external_id,
        ).order_by("-fetched_at", "-id")
        newest: set[str] | None = None
        every: set[str] = set()
        for record in windows.iterator():
            window = parse_window(record.payload)
            twins = {r.pending_of for r in window.rows if not r.pending and r.pending_of}
            newest = twins if newest is None else newest
            every |= twins
        if newest is None:
            continue  # no window stored yet; test_live_sync_ingests reports that
        checked += 1
        pending = Transaction.objects.filter(account=account, status=Transaction.Status.PENDING)
        in_newest = pending.filter(external_id__in=newest).count()
        assert in_newest == 0, (
            f"account {account.id}: {in_newest} pending row(s) whose booked twin is in its "
            "newest window"
        )
        in_any = pending.filter(external_id__in=every).count()
        assert in_any == 0, (
            f"account {account.id}: {in_any} pending row(s) whose booked twin is in a stored window"
        )
    assert checked, NO_BANKS


def test_live_accounts_have_recent_snapshots(acceptance_sync: SyncRun) -> None:
    from connections.models import BalanceSnapshot, RawRecord

    today = timezone.localdate()  # in settings.TIME_ZONE
    reporting = [
        account
        for account in live_banksync_accounts()
        if RawRecord.objects.filter(
            connection_id=account.connection_id,
            kind=RawRecord.Kind.BALANCES,
            account_external_id=account.external_id,
        ).exists()
    ]
    assert reporting, f"no live BankSync account has a stored balance read; {NO_BANKS}"
    stale = [
        account.id
        for account in reporting
        if not BalanceSnapshot.objects.filter(
            account=account, as_of__in=[today, today - timedelta(days=1)]
        ).exists()
    ]
    assert not stale, f"account(s) {stale} have no balance snapshot for {today} or the day before"
