"""Thin views: call the service, answer."""

from typing import Any

from django.utils import timezone
from drf_spectacular.utils import OpenApiResponse, extend_schema, inline_serializer
from rest_framework import serializers, status
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from ops import runjobs
from ops.runjobs import RunApiError
from ops.services import request_sync

_Started = inline_serializer("SyncStarted", {"execution": serializers.CharField()})
_Error = inline_serializer("SyncError", {"code": serializers.CharField()})


class SyncView(APIView):
    @extend_schema(
        request=None,
        responses={
            202: _Started,
            429: OpenApiResponse(
                _Error, description="Too soon. `Retry-After` says how many seconds to wait."
            ),
            502: OpenApiResponse(_Error, description="The Run API refused or was unreachable."),
        },
        operation_id="start_sync",
        summary="Start a sync",
        description=(
            "Starts the sync job when the app opens. It runs at most once an hour, at most 4 "
            "times a day on demand and 8 times a day in all. A refusal carries `Retry-After`."
        ),
    )
    def post(self, request: Request) -> Response:
        # Looked up at call time so tests can swap the runner for a fake.
        try:
            outcome = request_sync(now=timezone.now(), runner=runjobs.run_sync_job)
        except RunApiError as exc:
            return Response({"code": exc.code}, status=status.HTTP_502_BAD_GATEWAY)
        if not outcome.started:
            body: dict[str, Any] = {"code": "rate_limited"}
            return Response(
                body,
                status=status.HTTP_429_TOO_MANY_REQUESTS,
                headers={"Retry-After": str(outcome.retry_after)},
            )
        return Response({"execution": outcome.execution}, status=status.HTTP_202_ACCEPTED)
