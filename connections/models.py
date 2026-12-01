"""Providers, bank links, accounts, balances and untouched source payloads."""

from django.db import models
from django.db.models import F, Q

from spending.constraints import currency_check, reporting_amount_checks
from spending.validators import validate_currency_code


class ConnectorType(models.TextChoices):
    BANKSYNC = "banksync", "BankSync"
    TRADING212 = "trading212", "Trading 212 API + CSV"
    SCHWAB = "schwab", "Schwab Trader API"
    SIMPLEFIN = "simplefin", "SimpleFIN Bridge"
    FILE = "file", "File import"
    MANUAL = "manual", "Manual entry"


class Institution(models.Model):
    """One per provider. Rows are data: created by discovery or in the admin, never seeded."""

    name = models.CharField(max_length=100, unique=True)
    country = models.CharField(
        max_length=2, blank=True, help_text="ISO 3166-1 alpha-2; blank until set in the admin"
    )
    connector_type = models.CharField(max_length=20, choices=ConnectorType.choices)
    external_id = models.CharField(
        max_length=255,
        blank=True,
        db_default="",
        help_text="Provider's id for the institution, e.g. BankSync institutionId",
    )
    is_investing = models.BooleanField(
        default=False, db_default=False, help_text="Money sent here is investing, not spend"
    )
    notes = models.TextField(blank=True)

    class Meta:
        ordering = ["name"]
        constraints = [
            models.CheckConstraint(
                condition=Q(country="") | Q(country__regex=r"^[A-Z]{2}$"),
                name="institution_country_iso3166",
            ),
            models.UniqueConstraint(
                fields=["connector_type", "external_id"],
                condition=~Q(external_id=""),
                name="institution_unique_external_id",
            ),
        ]

    def __str__(self) -> str:
        return self.name


class Connection(models.Model):
    """One bank link. Credentials live in Secret Manager; we keep only a reference."""

    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        ACTIVE = "active", "Active"
        EXPIRED = "expired", "Expired"
        ERROR = "error", "Error"
        REVOKED = "revoked", "Revoked"

    institution = models.ForeignKey(
        Institution, on_delete=models.PROTECT, related_name="connections"
    )
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.PENDING)
    consent_expires_at = models.DateTimeField(null=True, blank=True)
    external_id = models.CharField(
        max_length=255,
        blank=True,
        db_default="",
        help_text="Provider's id for the bank, e.g. BankSync bid",
    )
    secret_ref = models.CharField(
        max_length=255, blank=True, help_text="Secret Manager resource name, never the secret"
    )
    last_synced_at = models.DateTimeField(null=True, blank=True)
    last_error = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["institution", "external_id"],
                condition=~Q(external_id=""),
                name="connection_unique_external_id",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.institution} ({self.get_status_display()})"


class Account(models.Model):
    """A normalised account at a provider."""

    class Type(models.TextChoices):
        CURRENT = "current", "Current"
        SAVINGS = "savings", "Savings"
        CARD = "card", "Card"
        LOAN = "loan", "Loan"
        BROKER = "broker", "Broker"
        PENSION = "pension", "Pension"

    connection = models.ForeignKey(Connection, on_delete=models.PROTECT, related_name="accounts")
    external_id = models.CharField(max_length=255, help_text="Provider's account id")
    name = models.CharField(max_length=200)
    # A file import renames the account only while `name` still equals this, so a rename
    # in the admin sticks.
    provider_name = models.CharField(
        max_length=200, blank=True, db_default="", help_text="The name the provider last gave"
    )
    type = models.CharField(max_length=20, choices=Type.choices)
    currency = models.CharField(max_length=3, validators=[validate_currency_code])
    is_active = models.BooleanField(default=True)
    history_start = models.DateField(
        null=True, blank=True, help_text="Earliest date ingest has fully fetched"
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["connection", "external_id"], name="account_unique_external_id"
            ),
            currency_check("account"),
        ]

    def __str__(self) -> str:
        return f"{self.name} ({self.currency})"


class BalanceSnapshot(models.Model):
    """Daily balance per account; the source of net-worth history."""

    account = models.ForeignKey(Account, on_delete=models.CASCADE, related_name="balances")
    as_of = models.DateField()
    amount = models.BigIntegerField(help_text="Minor units")
    currency = models.CharField(max_length=3, validators=[validate_currency_code])
    # In `reporting_currency`; the column keeps its first name until a contract migration.
    amount_reporting = models.BigIntegerField(
        null=True, blank=True, db_column="amount_gbp", help_text="Minor units"
    )
    reporting_currency = models.CharField(
        max_length=3, validators=[validate_currency_code], blank=True, default="", db_default=""
    )

    class Meta:
        ordering = ["-as_of"]
        constraints = [
            models.UniqueConstraint(fields=["account", "as_of"], name="balance_one_per_day"),
            currency_check("balancesnapshot"),
            *reporting_amount_checks("balancesnapshot"),
            models.CheckConstraint(
                condition=~Q(currency=F("reporting_currency")) | Q(amount_reporting=F("amount")),
                name="balancesnapshot_same_currency_matches",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.account} @ {self.as_of}"


class RawRecord(models.Model):
    """Untouched source data, stored before normalising so every stage can re-run."""

    class Kind(models.TextChoices):
        ACCOUNTS = "accounts", "Accounts"
        BALANCES = "balances", "Balances"
        TRANSACTIONS = "transactions", "Transactions"
        FILE = "file", "File import"

    connection = models.ForeignKey(Connection, on_delete=models.PROTECT, related_name="raw_records")
    kind = models.CharField(max_length=20, choices=Kind.choices)
    payload = models.JSONField()
    fetched_at = models.DateTimeField()
    account_external_id = models.CharField(
        max_length=255,
        blank=True,
        default="",
        db_default="",
        help_text="Provider's account id; blank for connection-level payloads",
    )
    content_hash = models.CharField(
        max_length=64,
        blank=True,
        db_default="",
        help_text="SHA-256 of the canonical payload without cache metadata",
    )
    hash = models.CharField(
        max_length=64, help_text="SHA-256 of account id, content_hash and fetched_at"
    )
    normalised_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-fetched_at"]
        indexes = [
            models.Index(fields=["kind", "normalised_at"], name="rawrecord_kind_normalised"),
            models.Index(
                fields=["connection", "kind", "account_external_id", "fetched_at"],
                name="rawrecord_latest_read",
            ),
            # An upload looks up earlier uploads of the same file across all connections.
            models.Index(fields=["kind", "content_hash"], name="rawrecord_kind_content_hash"),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["connection", "kind", "hash"], name="rawrecord_unique_payload"
            ),
            models.CheckConstraint(condition=~Q(hash=""), name="rawrecord_hash_not_empty"),
        ]

    def __str__(self) -> str:
        return f"{self.connection} {self.kind} @ {self.fetched_at:%Y-%m-%d %H:%M}"
