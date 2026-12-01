"""Device registration. Never log the token."""

from django.core.exceptions import ValidationError

from notify.models import Device

_HEX = set("0123456789abcdef")


def register_device(
    token: str, environment: str = Device.Environment.PRODUCTION
) -> tuple[Device, bool]:
    """Store the token (lowercased), mark it active and set its APNs environment.

    Returns the device and whether it is new.
    """
    token = token.strip().lower()
    if not 64 <= len(token) <= 200 or not set(token) <= _HEX:
        raise ValidationError({"apns_token": "Must be 64 to 200 hex characters."})
    device, created = Device.objects.get_or_create(
        apns_token=token, defaults={"environment": environment}
    )
    if not created:
        device.is_active = True
        device.environment = environment
        device.save(update_fields=["is_active", "environment", "last_seen_at"])
    return device, created
