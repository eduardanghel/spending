"""Push delivery: registered devices and at-most-once notifications."""

from django.db import models


class Device(models.Model):
    class Environment(models.TextChoices):
        SANDBOX = "sandbox", "Sandbox"
        PRODUCTION = "production", "Production"

    apns_token = models.CharField(max_length=200, unique=True)
    # TestFlight builds hold production tokens even against staging, so the APNs host
    # follows the device, not the backend.
    environment = models.CharField(
        max_length=10,
        choices=Environment.choices,
        default=Environment.PRODUCTION,
        db_default=Environment.PRODUCTION,
    )
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    last_seen_at = models.DateTimeField(auto_now=True)

    def __str__(self) -> str:
        # Token is a credential of sorts; show only the tail.
        return f"Device …{self.apns_token[-6:]}"


class Notification(models.Model):
    """One push. `dedupe_key` is unique so each logical alert is delivered at most once."""

    class Type(models.TextChoices):
        BUDGET_THRESHOLD = "budget_threshold", "Budget threshold"
        LARGE_TRANSACTION = "large_transaction", "Large transaction"
        SYNC_ISSUE = "sync_issue", "Sync / consent issue"
        WEEKLY_DIGEST = "weekly_digest", "Weekly digest"
        MONTH_END = "month_end", "Month-end recap"
        PENSION_REMINDER = "pension_reminder", "Pension reminder"
        SUBSCRIPTION_NEW = "subscription_new", "New subscription"
        SUBSCRIPTION_PRICE = "subscription_price", "Subscription price rise"
        PROMO_ENDING = "promo_ending", "Promo rate ending"
        WIDGET_REFRESH = "widget_refresh", "Widget refresh"

    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        SENDING = "sending", "Sending"
        SENT = "sent", "Sent"
        FAILED = "failed", "Failed"
        SKIPPED = "skipped", "Skipped"

    type = models.CharField(max_length=30, choices=Type.choices)
    payload = models.JSONField(default=dict, blank=True)
    dedupe_key = models.CharField(max_length=255, unique=True)
    created_at = models.DateTimeField(auto_now_add=True)
    sent_at = models.DateTimeField(null=True, blank=True)
    status = models.CharField(
        max_length=10,
        choices=Status.choices,
        default=Status.PENDING,
        db_default=Status.PENDING,
    )
    attempts = models.PositiveIntegerField(default=0, db_default=0)
    # A short code, never a response body.
    last_error = models.CharField(max_length=40, blank=True, default="", db_default="")
    send_after = models.DateTimeField(null=True, blank=True)
    claimed_at = models.DateTimeField(null=True, blank=True)
    # Device ids a run that ran out of time had already reached, so the next run sends
    # only to the rest and a phone never gets the row twice.
    sent_to = models.JSONField(default=list, blank=True, db_default=[])

    class Meta:
        ordering = ["-created_at"]
        indexes = [models.Index(fields=["status", "send_after"], name="notify_status_after_idx")]

    def __str__(self) -> str:
        return f"{self.get_type_display()} [{self.dedupe_key}]"
