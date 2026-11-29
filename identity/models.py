"""API sign-in: rotating refresh tokens, grouped into families."""

from django.contrib.auth.models import User
from django.db import models


class RefreshToken(models.Model):
    """One refresh token. Only its SHA-256 hash is stored.

    Every rotation stays in the same `family`, so reuse of a spent token can revoke the lot.
    """

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="refresh_tokens")
    family = models.UUIDField(db_index=True)
    token_hash = models.CharField(max_length=64, unique=True)
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()
    used_at = models.DateTimeField(null=True, blank=True)
    revoked_at = models.DateTimeField(null=True, blank=True)

    def __str__(self) -> str:
        return f"RefreshToken {self.family} ({self.user_id})"
