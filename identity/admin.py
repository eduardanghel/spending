from django.contrib import admin, messages
from django.db.models import QuerySet
from django.http import HttpRequest
from django.utils import timezone

from identity.models import RefreshToken


@admin.register(RefreshToken)
class RefreshTokenAdmin(admin.ModelAdmin[RefreshToken]):
    # token_hash is deliberately absent from every column and field.
    list_display = ("user", "family", "created_at", "expires_at", "used_at", "revoked_at")
    list_filter = ("revoked_at",)
    exclude = ("token_hash",)
    actions = ["revoke_family"]

    def has_add_permission(self, request: HttpRequest) -> bool:
        return False

    def has_change_permission(self, request: HttpRequest, obj: RefreshToken | None = None) -> bool:
        return False

    def has_delete_permission(self, request: HttpRequest, obj: RefreshToken | None = None) -> bool:
        return False

    @admin.action(description="Revoke every token in the selected families")
    def revoke_family(self, request: HttpRequest, queryset: QuerySet[RefreshToken]) -> None:
        families = queryset.values_list("family", flat=True)
        count = RefreshToken.objects.filter(
            family__in=list(families), revoked_at__isnull=True
        ).update(revoked_at=timezone.now())
        self.message_user(request, f"Revoked {count} token(s).", messages.SUCCESS)
