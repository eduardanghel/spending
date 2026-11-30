"""Sign-in, refresh and logout. They carry their own credential in the body, so they opt
out of the default access-token authentication. Refusals never say why."""

from typing import Any

from drf_spectacular.utils import OpenApiResponse, extend_schema, inline_serializer
from rest_framework import serializers, status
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


_TOKEN_PAIR = inline_serializer(
    "TokenPair",
    {
        "access": serializers.CharField(),
        "refresh": serializers.CharField(),
        "access_expires_in": serializers.IntegerField(),
    },
)
_REFUSAL = inline_serializer("Refusal", {"detail": serializers.CharField()})
_REFRESH_BODY = inline_serializer("RefreshBody", {"refresh": serializers.CharField()})
_APPLE_BODY = inline_serializer(
    "AppleSignInBody",
    {"identity_token": serializers.CharField(), "nonce": serializers.CharField()},
)


class _Anonymous(APIView):
    authentication_classes: list[type] = []
    permission_classes = [AllowAny]


class AppleSignInView(_Anonymous):
    @extend_schema(
        request=_APPLE_BODY,
        responses={200: _TOKEN_PAIR, 401: _REFUSAL},
        auth=[],
        operation_id="auth_apple",
        summary="Sign in with Apple",
        description=(
            "Exchanges an Apple identity token and its nonce for our own tokens: a 15-minute "
            "access JWT and a 30-day refresh token. Only allowlisted Apple users get in. "
            "No access token is needed. A refusal never says why."
        ),
    )
    def post(self, request: Request) -> Response:
        identity_token, nonce = (_field(request.data, n) for n in ("identity_token", "nonce"))
        if identity_token is None or nonce is None:
            return _refused("sign-in refused")
        try:
            return _pair(services.sign_in_with_apple(identity_token, nonce))
        except SafeError:
            return _refused("sign-in refused")


class RefreshView(_Anonymous):
    @extend_schema(
        request=_REFRESH_BODY,
        responses={200: _TOKEN_PAIR, 401: _REFUSAL},
        auth=[],
        operation_id="auth_refresh",
        summary="Swap a refresh token for a new pair",
        description=(
            "Returns a fresh access token and a new refresh token. The old refresh token "
            "stops working, and reusing it revokes the whole sign-in. No access token is "
            "needed."
        ),
    )
    def post(self, request: Request) -> Response:
        token = _field(request.data, "refresh")
        if token is None:
            return _refused("token refused")
        try:
            return _pair(services.refresh(token))
        except services.TokenRefused:
            return _refused("token refused")


class LogoutView(_Anonymous):
    @extend_schema(
        request=_REFRESH_BODY,
        responses={204: OpenApiResponse(description="Logged out")},
        auth=[],
        operation_id="auth_logout",
        summary="Log out",
        description=(
            "Revokes the sign-in the refresh token belongs to. It answers 204 even for an "
            "unknown token, so it gives nothing away. No access token is needed."
        ),
    )
    def post(self, request: Request) -> Response:
        token = _field(request.data, "refresh")
        if token is not None:
            services.logout(token)
        return Response(status=status.HTTP_204_NO_CONTENT)


class MeView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(
        responses=inline_serializer("Me", {"user": serializers.IntegerField()}),
        operation_id="me",
        summary="Who the access token belongs to",
        description="Returns the signed-in user's id. Handy for checking a token still works.",
    )
    def get(self, request: Request) -> Response:
        return Response({"user": request.user.pk})
