"""Device registration. Never log the token."""

from django.core.exceptions import ValidationError

from notify.models import Device

_HEX = set("0123456789abcdef")


def register_device(token: str) -> tuple[Device, bool]:
    """Store the token (lowercased) and mark it active. Returns the device and whether it is new."""
    token = token.strip().lower()
    if not 64 <= len(token) <= 200 or not set(token) <= _HEX:
        raise ValidationError({"apns_token": "Must be 64 to 200 hex characters."})
    device, created = Device.objects.get_or_create(apns_token=token)
    if not created and not device.is_active:
        device.is_active = True
        device.save(update_fields=["is_active", "last_seen_at"])
    elif not created:
        device.save(update_fields=["last_seen_at"])
    return device, created
