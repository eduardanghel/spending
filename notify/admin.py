from django.contrib import admin

from notify.models import Device, Notification


@admin.register(Device)
class DeviceAdmin(admin.ModelAdmin[Device]):
    list_display = ("__str__", "environment", "is_active", "created_at", "last_seen_at")
    list_filter = ("environment", "is_active")


@admin.register(Notification)
class NotificationAdmin(admin.ModelAdmin[Notification]):
    list_display = (
        "type",
        "dedupe_key",
        "status",
        "attempts",
        "last_error",
        "created_at",
        "sent_at",
    )
    list_filter = ("status", "type", "sent_at")
    search_fields = ("dedupe_key",)
