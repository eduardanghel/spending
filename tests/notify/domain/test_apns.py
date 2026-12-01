import random
from datetime import UTC, datetime, timedelta

import pytest

from notify.domain.apns import (
    Outcome,
    Push,
    apns_body,
    collapse_id,
    outcome,
    provider_claims,
    token_iat,
)

T0 = datetime(2026, 11, 30, 0, 0, 0, tzinfo=UTC)


def test_iat_is_stable_within_40_minutes_and_never_older() -> None:
    assert token_iat(T0) == token_iat(T0 + timedelta(minutes=39, seconds=59))
    assert token_iat(T0 + timedelta(minutes=40)) == token_iat(T0) + 2400
    rng = random.Random(1)  # noqa: S311
    for _ in range(1000):
        now = T0 + timedelta(seconds=rng.randrange(0, 10 * 86400))
        assert 0 <= int(now.timestamp()) - token_iat(now) < 2400


def test_provider_claims() -> None:
    assert provider_claims("TEAM123456", T0) == {"iss": "TEAM123456", "iat": token_iat(T0)}


@pytest.mark.parametrize(
    ("status", "reason", "expected"),
    [
        (200, "", Outcome.SENT),
        (410, "Unregistered", Outcome.DROP_DEVICE),
        (410, "", Outcome.DROP_DEVICE),
        (400, "BadDeviceToken", Outcome.DROP_DEVICE),
        (400, "DeviceTokenNotForTopic", Outcome.DROP_DEVICE),
        (400, "BadTopic", Outcome.CONFIG_ERROR),
        (400, "", Outcome.CONFIG_ERROR),
        (403, "InvalidProviderToken", Outcome.CONFIG_ERROR),
        (403, "", Outcome.CONFIG_ERROR),
        (429, "TooManyRequests", Outcome.RETRY),
        (500, "InternalServerError", Outcome.RETRY),
        (503, "ServiceUnavailable", Outcome.RETRY),
        (0, "", Outcome.RETRY),
    ],
)
def test_outcome_table(status: int, reason: str, expected: Outcome) -> None:
    assert outcome(status, reason) is expected


def test_apns_body_shapes() -> None:
    alert = Push("alert", "T", "B", "spending://home", "c")
    assert apns_body(alert) == {
        "aps": {"alert": {"title": "T", "body": "B"}, "sound": "default"},
        "link": "spending://home",
    }
    assert apns_body(Push("background", "", "", "", "c")) == {"aps": {"content-available": 1}}


def test_collapse_id_fits_64_bytes_and_is_stable() -> None:
    key = "budget_threshold:" + "x" * 300
    assert len(collapse_id(key)) == 64
    assert collapse_id(key) == collapse_id(key)
    assert collapse_id(key) != collapse_id(key + "y")
