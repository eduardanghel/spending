"""Push delivery: registered devices and at-most-once notifications."""

from django.db import models


class Device(models.Model):
    apns_token = models.CharField(max_length=200, unique=True)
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

    type = models.CharField(max_length=30, choices=Type.choices)
    payload = models.JSONField(default=dict, blank=True)
    dedupe_key = models.CharField(max_length=255, unique=True)
    created_at = models.DateTimeField(auto_now_add=True)
    sent_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self) -> str:
        return f"{self.get_type_display()} [{self.dedupe_key}]"
