from django.contrib import admin

from connections.models import Account, BalanceSnapshot, Connection, Institution, RawRecord


@admin.register(Institution)
class InstitutionAdmin(admin.ModelAdmin[Institution]):
    list_display = ("name", "country", "connector_type", "external_id", "is_investing")
    list_filter = ("country", "connector_type", "is_investing")
    search_fields = ("name", "external_id")
    fields = ("name", "connector_type", "external_id", "country", "is_investing", "notes")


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
