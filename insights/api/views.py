"""Thin views: parse the query, call a selector, serialise."""

import datetime as dt
import re

from django.utils import timezone
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework.exceptions import ParseError
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from insights import selectors
from insights.api.serializers import SummarySerializer, WidgetSerializer

_MONTH = re.compile(r"(\d{4})-(\d{2})")


def parse_month(raw: str) -> dt.date:
    """Strict YYYY-MM to the first of that month."""
    match = _MONTH.fullmatch(raw)
    if match is None or not 1 <= int(match[2]) <= 12 or not 1900 <= int(match[1]) <= 2999:
        raise ParseError("month must look like 2026-11.")
    return dt.date(int(match[1]), int(match[2]), 1)


class SummaryView(APIView):
    @extend_schema(
        parameters=[
            OpenApiParameter("month", str, description="YYYY-MM. Defaults to the current month.")
        ],
        responses=SummarySerializer,
        operation_id="summary",
    )
    def get(self, request: Request) -> Response:
        today = timezone.localdate()
        raw = request.query_params.get("month")
        month = parse_month(raw) if raw is not None else today.replace(day=1)
        return Response(SummarySerializer(selectors.summary_report(month, today=today)).data)


class WidgetView(APIView):
    @extend_schema(responses=WidgetSerializer, operation_id="widget")
    def get(self, request: Request) -> Response:
        return Response(WidgetSerializer(selectors.widget(timezone.localdate())).data)
