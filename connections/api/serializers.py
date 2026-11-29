from typing import Any

from rest_framework import serializers


class ConnectionHealthSerializer(serializers.Serializer[Any]):
    id = serializers.IntegerField()
    institution = serializers.CharField()
    status = serializers.CharField()
    last_synced_at = serializers.DateTimeField(allow_null=True)
    consent_expires_at = serializers.DateTimeField(allow_null=True)
    last_error_code = serializers.CharField(allow_null=True)
