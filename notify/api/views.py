"""Thin views: validate, call the service, answer."""

from django.core.exceptions import ValidationError as DjangoValidationError
from drf_spectacular.utils import extend_schema
from rest_framework import status
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from notify.api.serializers import DeviceRegistration
from notify.services import register_device
from spending.api import validation_error


class DevicesView(APIView):
    @extend_schema(
        request=DeviceRegistration,
        responses={201: None, 200: None},
        operation_id="register_device",
        summary="Register a push token",
        description=(
            "Registers this device's APNs token, or re-activates a known one. Answers 201 "
            "for a new device and 200 for a known one, so the same token twice keeps one device."
        ),
    )
    def post(self, request: Request) -> Response:
        body = DeviceRegistration(data=request.data)
        body.is_valid(raise_exception=True)
        try:
            _, created = register_device(
                body.validated_data["apns_token"], body.validated_data["environment"]
            )
        except DjangoValidationError as exc:
            raise validation_error(exc) from None
        return Response(status=status.HTTP_201_CREATED if created else status.HTTP_200_OK)
