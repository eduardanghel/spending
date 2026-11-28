from collections.abc import Callable

from connections.models import Account
from ledger.models import Transaction


def test_bulk_create_upserts_on_account_and_dedupe_hash(
    account: Account, make_txn: Callable[..., Transaction]
) -> None:
    first = make_txn(dedupe_hash="k", merchant="Old")

    def upsert(merchant: str) -> None:
        Transaction.objects.bulk_create(
            [
                Transaction(
                    account=account,
                    dedupe_hash="k",
                    booked_on=first.booked_on,
                    amount=first.amount,
                    currency="GBP",
                    merchant=merchant,
                )
            ],
            update_conflicts=True,
            unique_fields=["account", "dedupe_hash"],
            update_fields=["merchant"],
        )

    upsert("Middle")
    upsert("New")
    rows = Transaction.objects.filter(account=account, dedupe_hash="k")
    assert [t.merchant for t in rows] == ["New"]
