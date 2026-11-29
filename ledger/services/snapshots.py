"""The one writer of `BalanceSnapshot` rows, shared by balance reads and statement files."""

from datetime import date

from django.conf import settings

from connections.models import Account, BalanceSnapshot

_OWED = (Account.Type.CARD, Account.Type.LOAN)


def write_snapshot(account: Account, as_of: date, amount: int, currency: str) -> None:
    """Upsert the account's balance for `as_of`. Card and loan balances are stored as
    money owed, so negative whatever sign the source used."""
    amount = -abs(amount) if account.type in _OWED else amount
    reporting = settings.REPORTING_CURRENCY
    existing = BalanceSnapshot.objects.filter(account=account, as_of=as_of).first()
    converted: tuple[int | None, str] = (None, "")  # the FX stage converts the rest
    if currency == reporting:
        converted = (amount, reporting)
    elif (
        existing is not None
        and (existing.amount, existing.currency) == (amount, currency)
        and existing.reporting_currency == reporting
    ):
        # Unchanged read: keep the conversion the FX stage made, unless it was made into
        # a reporting currency that is no longer the setting.
        converted = (existing.amount_reporting, existing.reporting_currency)
    BalanceSnapshot.objects.update_or_create(
        account=account,
        as_of=as_of,
        defaults={
            "amount": amount,
            "currency": currency,
            "amount_reporting": converted[0],
            "reporting_currency": converted[1],
        },
    )
