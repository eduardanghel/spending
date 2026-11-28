import logging

import pytest
from django.test import Client

from spending.logging import JsonFormatter, TraceContext, current_trace
from spending.middleware import parse_cloud_trace_context, parse_traceparent

TRACE = "4bf92f3577b34da6a3ce929d0e0e4736"
SPAN = "00f067aa0ba902b7"


def test_traceparent_valid() -> None:
    assert parse_traceparent(f"00-{TRACE}-{SPAN}-01") == TraceContext(TRACE, SPAN)


def test_traceparent_upper_case_is_normalised() -> None:
    value = f"00-{TRACE.upper()}-{SPAN.upper()}-01"
    assert parse_traceparent(value) == TraceContext(TRACE, SPAN)


@pytest.mark.parametrize(
    "value",
    [
        "",
        "garbage",
        f"00-{'0' * 32}-{SPAN}-01",
        f"00-{TRACE}-{'0' * 16}-01",
        f"00-{TRACE[:-1]}-{SPAN}-01",
        f"00-{TRACE}-{SPAN[:-1]}-01",
        f"00-{TRACE[:-1]}g-{SPAN}-01",
        f"00-{TRACE}-{SPAN}-1",
        f"00-{TRACE}-{SPAN}",
        f"00-{TRACE}-{SPAN}-01-extra",
    ],
)
def test_traceparent_invalid(value: str) -> None:
    assert parse_traceparent(value) is None


def test_cloud_trace_context_valid() -> None:
    assert parse_cloud_trace_context(f"{TRACE}/123;o=1") == TraceContext(TRACE, "000000000000007b")
    assert parse_cloud_trace_context(f"{TRACE}/123") == TraceContext(TRACE, "000000000000007b")


def test_cloud_trace_context_without_span() -> None:
    assert parse_cloud_trace_context(TRACE) == TraceContext(TRACE, None)
    assert parse_cloud_trace_context(f"{TRACE};o=1") == TraceContext(TRACE, None)


def test_cloud_trace_context_max_span() -> None:
    assert parse_cloud_trace_context(f"{TRACE}/{2**64 - 1}") == TraceContext(TRACE, "f" * 16)


@pytest.mark.parametrize(
    "value",
    [
        "",
        "short/1",
        f"{TRACE[:-1]}g/1",
        f"{TRACE}/0",
        f"{TRACE}/{2**64}",
        f"{TRACE}/abc",
        f"{TRACE}/-5",
        f"{TRACE}/",
    ],
)
def test_cloud_trace_context_invalid(value: str) -> None:
    assert parse_cloud_trace_context(value) is None


def request_records(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.name == "spending.request"]


def test_request_line_logs_route_not_path(client: Client, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger="spending.request")
    client.get("/health?q=Tesco")
    records = request_records(caplog)
    assert len(records) == 1
    record = records[0]
    assert record.levelno == logging.INFO
    assert record.getMessage() == "request"
    fields = record.fields  # type: ignore[attr-defined]
    duration = fields.pop("duration_ms")
    assert isinstance(duration, int)
    assert fields == {"method": "GET", "route": "health", "status": 200}
    assert "Tesco" not in JsonFormatter().format(record)


def test_unmatched_route_logged_as_placeholder(
    client: Client, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="spending.request")
    client.get("/nope/Tesco")
    records = request_records(caplog)
    assert len(records) == 1
    assert records[0].fields["route"] == "<unmatched>"  # type: ignore[attr-defined]
    assert records[0].fields["status"] == 404  # type: ignore[attr-defined]
    assert "Tesco" not in JsonFormatter().format(records[0])


def test_trace_context_reset_after_request(client: Client) -> None:
    assert current_trace.get() is None
    client.get("/health", headers={"traceparent": f"00-{TRACE}-{SPAN}-01"})
    assert current_trace.get() is None


def test_trace_visible_to_request_line(
    client: Client, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    caplog.set_level(logging.INFO, logger="spending.request")
    seen: list[TraceContext | None] = []

    class Spy(logging.Filter):
        def filter(self, record: logging.LogRecord) -> bool:
            seen.append(current_trace.get())
            return True

    spy = Spy()
    logging.getLogger("spending.request").addFilter(spy)
    try:
        client.get("/health", headers={"x-cloud-trace-context": f"{TRACE}/5;o=1"})
    finally:
        logging.getLogger("spending.request").removeFilter(spy)
    assert seen == [TraceContext(TRACE, "0000000000000005")]


def test_traceparent_wins_over_cloud_header(client: Client) -> None:
    seen: list[TraceContext | None] = []

    class Spy(logging.Filter):
        def filter(self, record: logging.LogRecord) -> bool:
            seen.append(current_trace.get())
            return True

    spy = Spy()
    logging.getLogger("spending.request").addFilter(spy)
    logging.getLogger("spending.request").setLevel(logging.INFO)
    try:
        client.get(
            "/health",
            headers={
                "traceparent": f"00-{TRACE}-{SPAN}-01",
                "x-cloud-trace-context": f"{'a' * 32}/5",
            },
        )
        client.get(
            "/health",
            headers={"traceparent": "bad", "x-cloud-trace-context": f"{'a' * 32}/5"},
        )
    finally:
        logging.getLogger("spending.request").removeFilter(spy)
        logging.getLogger("spending.request").setLevel(logging.NOTSET)
    assert seen == [TraceContext(TRACE, SPAN), TraceContext("a" * 32, "0000000000000005")]
