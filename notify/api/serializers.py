from typing import Any

from rest_framework import serializers


class DeviceRegistration(serializers.Serializer[Any]):
    apns_token = serializers.CharField(max_length=200)
