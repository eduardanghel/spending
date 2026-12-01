from typing import Any

from rest_framework import serializers

from notify.models import Device


class DeviceRegistration(serializers.Serializer[Any]):
    apns_token = serializers.CharField(max_length=200)
    environment = serializers.ChoiceField(
        choices=Device.Environment.choices, default=Device.Environment.PRODUCTION
    )
