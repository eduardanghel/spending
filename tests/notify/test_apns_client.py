import io
import json
import logging
import logging.config
from datetime import UTC, datetime, timedelta

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from django.test import override_settings

from notify.apns import ApnsClient, apns_enabled, build_http
from notify.domain.apns import Outcome, Push, apns_body, token_iat
from spending.logging import logging_config

NOW = datetime(2026, 3, 1, 12, 0, tzinfo=UTC)
TOPIC = "io.example.spending"


@pytest.fixture(scope="module")
def key() -> ec.EllipticCurvePrivateKey:
    return ec.generate_private_key(ec.SECP256R1())


@pytest.fixture(scope="module")
def key_pem(key: ec.EllipticCurvePrivateKey) -> str:
    return key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()


ALERT = Push("alert", "Title", "Body", "spending://x", "c" * 64)
BACKGROUND = Push("background", "", "", "", "d" * 64)


def make(
    key_pem: str, transport: httpx.MockTransport | None = None
) -> tuple[ApnsClient, list[httpx.Request]]:
    seen: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200)

    http = httpx.Client(transport=transport or httpx.MockTransport(respond))
    return ApnsClient(key_pem, "KEYID12345", "TEAMID6789", TOPIC, http), seen


def test_alert_request_shape(key_pem: str) -> None:
    client, seen = make(key_pem)
    result = client.send("abc123", "production", ALERT, NOW)
    (req,) = seen
    assert (result.status, result.outcome) == (200, Outcome.SENT)
    assert req.method == "POST"
    assert str(req.url) == "https://api.push.apple.com/3/device/abc123"
    assert req.headers["authorization"].startswith("bearer ")
    assert req.headers["apns-topic"] == TOPIC
    assert req.headers["apns-push-type"] == "alert"
    assert req.headers["apns-priority"] == "10"
    assert req.headers["apns-collapse-id"] == ALERT.collapse_id
    assert req.headers["apns-expiration"] == str(int((NOW + timedelta(hours=24)).timestamp()))
    assert json.loads(req.content) == apns_body(ALERT)


def test_background_push_type_and_priority(key_pem: str) -> None:
    client, seen = make(key_pem)
    client.send("abc123", "production", BACKGROUND, NOW)
    assert seen[0].headers["apns-push-type"] == "background"
    assert seen[0].headers["apns-priority"] == "5"


def test_sandbox_device_goes_to_sandbox_host(key_pem: str) -> None:
    client, seen = make(key_pem)
    client.send("abc123", "sandbox", ALERT, NOW)
    assert seen[0].url.host == "api.sandbox.push.apple.com"


def test_jwt_verifies_with_public_key_and_has_bucketed_iat(
    key: ec.EllipticCurvePrivateKey, key_pem: str
) -> None:
    client, seen = make(key_pem)
    client.send("t", "production", ALERT, NOW)
    token = seen[0].headers["authorization"].removeprefix("bearer ")
    claims = jwt.decode(
        token, key.public_key(), algorithms=["ES256"], options={"verify_iat": False}
    )
    assert claims == {"iss": "TEAMID6789", "iat": token_iat(NOW)}
    header = jwt.get_unverified_header(token)
    assert header["alg"] == "ES256"
    assert header["kid"] == "KEYID12345"


def test_same_bucket_reuses_token_new_bucket_rebuilds(key_pem: str) -> None:
    client, seen = make(key_pem)
    client.send("t", "production", ALERT, NOW)
    client.send("t", "production", ALERT, NOW + timedelta(seconds=30))
    client.send("t", "production", ALERT, NOW + timedelta(hours=1))
    tokens = [r.headers["authorization"] for r in seen]
    assert tokens[0] == tokens[1]
    assert tokens[2] != tokens[0]


def test_timeout_is_retry(key_pem: str) -> None:
    def boom(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow", request=request)

    client, _ = make(key_pem, httpx.MockTransport(boom))
    result = client.send("t", "production", ALERT, NOW)
    assert (result.status, result.outcome) == (0, Outcome.RETRY)


def test_reason_parsed_from_error_body(key_pem: str) -> None:
    def bad(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"reason": "BadDeviceToken"})

    client, _ = make(key_pem, httpx.MockTransport(bad))
    result = client.send("t", "production", ALERT, NOW)
    assert (result.status, result.reason, result.outcome) == (
        400,
        "BadDeviceToken",
        Outcome.DROP_DEVICE,
    )


def test_unparseable_error_body_gives_empty_reason(key_pem: str) -> None:
    def bad(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, content=b"<html>")

    client, _ = make(key_pem, httpx.MockTransport(bad))
    result = client.send("t", "production", ALERT, NOW)
    assert (result.status, result.reason, result.outcome) == (503, "", Outcome.RETRY)


def test_build_http_has_a_ten_second_timeout() -> None:
    http = build_http()
    try:
        assert http.timeout == httpx.Timeout(10.0)
    finally:
        http.close()


def test_apns_enabled_needs_all_three_settings() -> None:
    with override_settings(APNS_KEY_ID="k", APNS_TEAM_ID="t", APNS_TOPIC="x"):
        assert apns_enabled()
    for missing in ("APNS_KEY_ID", "APNS_TEAM_ID", "APNS_TOPIC"):
        values = {"APNS_KEY_ID": "k", "APNS_TEAM_ID": "t", "APNS_TOPIC": "x", missing: ""}
        with override_settings(**values):
            assert not apns_enabled()


def test_a_send_logs_no_device_token_under_the_project_logging(key_pem: str) -> None:
    root = logging.getLogger()
    saved = (root.handlers[:], root.level)
    logging.config.dictConfig(logging_config("INFO", "json"))
    stream = io.StringIO()
    capture = logging.StreamHandler(stream)
    root.addHandler(capture)
    try:
        client, _ = make(key_pem)
        client.send("secret-device-token", "production", ALERT, NOW)
    finally:
        root.removeHandler(capture)
        root.handlers[:] = saved[0]
        root.setLevel(saved[1])
        for name in ("httpx", "httpcore"):
            logging.getLogger(name).setLevel(logging.NOTSET)
    assert "secret-device-token" not in stream.getvalue()
