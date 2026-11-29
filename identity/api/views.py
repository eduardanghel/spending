"""Sign-in, refresh and logout. They carry their own credential in the body, so they opt
out of the default access-token authentication. Refusals never say why."""

from typing import Any

from rest_framework import status
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from identity import services
from spending.errors import SafeError


def _field(data: Any, name: str) -> str | None:
    value = data.get(name) if isinstance(data, dict) else None
    # ASCII only: real tokens are, and a lone surrogate in the JSON can't be encoded to bytes.
    return value if isinstance(value, str) and value and value.isascii() else None


def _pair(pair: services.TokenPair) -> Response:
    return Response(
        {
            "access": pair.access,
            "refresh": pair.refresh,
            "access_expires_in": pair.access_expires_in,
        }
    )


def _refused(detail: str) -> Response:
    return Response({"detail": detail}, status=status.HTTP_401_UNAUTHORIZED)


class _Anonymous(APIView):
    authentication_classes: list[type] = []
    permission_classes = [AllowAny]


class AppleSignInView(_Anonymous):
    def post(self, request: Request) -> Response:
        identity_token, nonce = (_field(request.data, n) for n in ("identity_token", "nonce"))
        if identity_token is None or nonce is None:
            return _refused("sign-in refused")
        try:
            return _pair(services.sign_in_with_apple(identity_token, nonce))
        except SafeError:
            return _refused("sign-in refused")


class RefreshView(_Anonymous):
    def post(self, request: Request) -> Response:
        token = _field(request.data, "refresh")
        if token is None:
            return _refused("token refused")
        try:
            return _pair(services.refresh(token))
        except services.TokenRefused:
            return _refused("token refused")


class LogoutView(_Anonymous):
    def post(self, request: Request) -> Response:
        token = _field(request.data, "refresh")
        if token is not None:
            services.logout(token)
        return Response(status=status.HTTP_204_NO_CONTENT)


class MeView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request: Request) -> Response:
        return Response({"user": request.user.pk})
