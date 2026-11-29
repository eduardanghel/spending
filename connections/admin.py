from django.contrib import admin
from django.http import HttpRequest

from connections.models import Account, BalanceSnapshot, Connection, Institution, RawRecord


@admin.register(Institution)
class InstitutionAdmin(admin.ModelAdmin[Institution]):
    list_display = ("name", "country", "connector_type", "external_id", "is_investing")
    list_filter = ("country", "connector_type", "is_investing")
    search_fields = ("name", "external_id")
    fields = ("name", "connector_type", "external_id", "country", "is_investing", "notes")

    def get_readonly_fields(
        self, request: HttpRequest, obj: Institution | None = None
    ) -> tuple[str, ...]:
        """Freeze the connector type once a connection exists. Switching it would hand the
        institution's accounts to another reader: the valuations stage would delete a
        provider's snapshots, or leave valuation snapshots behind going the other way."""
        fields = tuple(super().get_readonly_fields(request, obj))
        if obj is not None and obj.connections.exists():
            fields += ("connector_type",)
        return fields


@admin.register(Connection)
class ConnectionAdmin(admin.ModelAdmin[Connection]):
    list_display = ("institution", "external_id", "status", "consent_expires_at", "last_synced_at")
    list_filter = ("status", "institution__connector_type", "institution")
    readonly_fields = ("created_at", "updated_at")


@admin.register(Account)
class AccountAdmin(admin.ModelAdmin[Account]):
    list_display = ("name", "type", "currency", "connection", "is_active")
    list_filter = ("type", "currency", "is_active", "connection__institution")
    search_fields = ("name",)
    readonly_fields = ("provider_name",)

    def get_readonly_fields(
        self, request: HttpRequest, obj: Account | None = None
    ) -> tuple[str, ...]:
        """Freeze the currency once valuations exist, since they are all in the old one."""
        fields = tuple(super().get_readonly_fields(request, obj))
        if obj is not None and obj.valuations.exists():
            fields += ("currency",)
        return fields


@admin.register(BalanceSnapshot)
class BalanceSnapshotAdmin(admin.ModelAdmin[BalanceSnapshot]):
    list_display = (
        "account",
        "as_of",
        "amount",
        "currency",
        "amount_reporting",
        "reporting_currency",
    )
    list_filter = ("currency", "account")
    date_hierarchy = "as_of"


@admin.register(RawRecord)
class RawRecordAdmin(admin.ModelAdmin[RawRecord]):
    list_display = ("connection", "kind", "fetched_at", "hash")
    list_filter = ("kind", "connection__institution")
    date_hierarchy = "fetched_at"
