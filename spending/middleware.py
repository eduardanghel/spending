"""Request middleware: trace correlation and one log line per request."""

import logging
import re
import time
from collections.abc import Callable

from django.http import HttpRequest, HttpResponse
from django.urls import resolve

from spending.logging import TraceContext, current_trace

request_logger = logging.getLogger("spending.request")

HEALTH_PATH = "/health"

_TRACEPARENT = re.compile(r"00-([0-9a-fA-F]{32})-([0-9a-fA-F]{16})-[0-9a-fA-F]{2}")
_TRACE_ID = re.compile(r"[0-9a-fA-F]{32}")
_DECIMAL = re.compile(r"[0-9]{1,20}")


def parse_traceparent(value: str) -> TraceContext | None:
    """W3C `traceparent`. Hex is normalised to lower case; all-zero ids are rejected."""
    match = _TRACEPARENT.fullmatch(value.strip())
    if match is None:
        return None
    trace_id, span_id = match.group(1).lower(), match.group(2).lower()
    if int(trace_id, 16) == 0 or int(span_id, 16) == 0:
        return None
    return TraceContext(trace_id, span_id)


def parse_cloud_trace_context(value: str) -> TraceContext | None:
    """Google's `X-Cloud-Trace-Context`: `TRACE[/SPAN][;o=OPTIONS]`, SPAN in decimal."""
    head = value.strip().split(";", 1)[0]
    trace_part, sep, span_part = head.partition("/")
    if _TRACE_ID.fullmatch(trace_part) is None:
        return None
    trace_id = trace_part.lower()
    if int(trace_id, 16) == 0:
        return None
    if not sep:
        return TraceContext(trace_id, None)
    if _DECIMAL.fullmatch(span_part) is None:
        return None
    span = int(span_part)
    if span == 0 or span >= 2**64:
        return None
    return TraceContext(trace_id, format(span, "016x"))


def _trace_from(request: HttpRequest) -> TraceContext | None:
    trace = None
    header = request.headers.get("traceparent")
    if header is not None:
        trace = parse_traceparent(header)
    if trace is None:
        header = request.headers.get("x-cloud-trace-context")
        if header is not None:
            trace = parse_cloud_trace_context(header)
    return trace


class TraceMiddleware:
    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        token = current_trace.set(_trace_from(request))
        start = time.perf_counter()
        try:
            response = self.get_response(request)
            match = request.resolver_match
            route = match.route if match is not None and match.route else "<unmatched>"
            request_logger.info(
                "request",
                extra={
                    "fields": {
                        "method": request.method,
                        "route": route,
                        "status": response.status_code,
                        "duration_ms": int((time.perf_counter() - start) * 1000),
                    }
                },
            )
            return response
        finally:
            current_trace.reset(token)


class HealthMiddleware:
    """Answers `/health` before anything reads the Host header.

    Cloud Run's startup probe and the deploy smoke test don't necessarily send a host that
    ALLOWED_HOSTS lists, and the liveness answer holds nothing a forged host could bend.
    Every other path goes on to Django's host check.
    """

    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        if request.path_info != HEALTH_PATH:
            return self.get_response(request)
        match = resolve(request.path_info)
        request.resolver_match = match
        response: HttpResponse = match.func(request, *match.args, **match.kwargs)
        return response
