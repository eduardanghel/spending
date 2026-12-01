"""Where Eddie lives and which currency he reports in are settings, not code."""

import os
import subprocess
import sys

import pytest

_PRINT = "import django; django.setup(); from django.conf import settings; "


def _run(code: str, **env: str) -> subprocess.CompletedProcess[str]:
    full_env = {**os.environ, "DJANGO_SETTINGS_MODULE": "spending.settings", **env}
    return subprocess.run(  # noqa: S603
        [sys.executable, "-c", _PRINT + code],
        env=full_env,
        capture_output=True,
        text=True,
        check=False,
    )


def test_reporting_currency_and_time_zone_come_from_the_environment() -> None:
    out = _run(
        "print(settings.REPORTING_CURRENCY, settings.TIME_ZONE)",
        REPORTING_CURRENCY="CHF",
        TIME_ZONE="Europe/Zurich",
    )
    assert out.returncode == 0, out.stderr
    assert out.stdout.split() == ["CHF", "Europe/Zurich"]


@pytest.mark.parametrize("bad", ["chf", "ZZZ", "XAU", "GB"])
def test_an_unknown_reporting_currency_stops_startup(bad: str) -> None:
    out = _run("print(settings.REPORTING_CURRENCY)", REPORTING_CURRENCY=bad)
    assert out.returncode != 0
    assert "REPORTING_CURRENCY" in out.stderr


def test_an_unknown_time_zone_stops_startup() -> None:
    out = _run("print(settings.TIME_ZONE)", TIME_ZONE="Mars/Olympus_Mons")
    assert out.returncode != 0


def test_apple_lists_default_empty_and_are_split_on_commas() -> None:
    out = _run("print(settings.APPLE_AUDIENCES, settings.APPLE_ALLOWED_SUBS)")
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "() ()"
    out = _run(
        "print(settings.APPLE_AUDIENCES, settings.APPLE_ALLOWED_SUBS)",
        APPLE_AUDIENCES=" com.a.app , ,com.b.app",
        APPLE_ALLOWED_SUBS="001.x",
    )
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "('com.a.app', 'com.b.app') ('001.x',)"


@pytest.mark.parametrize("name", ["APPLE_AUDIENCES", "APPLE_ALLOWED_SUBS"])
def test_an_apple_entry_with_inner_whitespace_stops_startup(name: str) -> None:
    out = _run("print(1)", **{name: "good.one,bad one"})
    assert out.returncode != 0
    assert name in out.stderr


def test_categoriser_settings_default() -> None:
    env = {k: v for k, v in os.environ.items() if not k.startswith("CATEGORISER_")}
    out = subprocess.run(  # noqa: S603
        [
            sys.executable,
            "-c",
            _PRINT + "print(repr(settings.CATEGORISER_MODEL), settings.CATEGORISER_LOCATION,"
            " repr(settings.CATEGORISER_MIN_CONFIDENCE), settings.CATEGORISER_BATCH,"
            " settings.CATEGORISER_MAX_CALLS)",
        ],
        env={**env, "DJANGO_SETTINGS_MODULE": "spending.settings"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert out.returncode == 0, out.stderr
    assert out.stdout.split() == ["''", "eu", "Decimal('0.8')", "40", "25"]


def test_categoriser_settings_come_from_the_environment() -> None:
    out = _run(
        "print(settings.CATEGORISER_MODEL, settings.CATEGORISER_LOCATION,"
        " repr(settings.CATEGORISER_MIN_CONFIDENCE), settings.CATEGORISER_BATCH,"
        " settings.CATEGORISER_MAX_CALLS)",
        CATEGORISER_MODEL="gemini-x",
        CATEGORISER_LOCATION="global",
        CATEGORISER_MIN_CONFIDENCE="1",
        CATEGORISER_BATCH="100",
        CATEGORISER_MAX_CALLS="1",
    )
    assert out.returncode == 0, out.stderr
    assert out.stdout.split() == ["gemini-x", "global", "Decimal('1')", "100", "1"]


@pytest.mark.parametrize(
    ("name", "bad"),
    [
        ("CATEGORISER_MIN_CONFIDENCE", "0"),
        ("CATEGORISER_MIN_CONFIDENCE", "-0.1"),
        ("CATEGORISER_MIN_CONFIDENCE", "1.01"),
        ("CATEGORISER_MIN_CONFIDENCE", "NaN"),
        ("CATEGORISER_MIN_CONFIDENCE", "Infinity"),
        ("CATEGORISER_MIN_CONFIDENCE", "high"),
        ("CATEGORISER_BATCH", "0"),
        ("CATEGORISER_BATCH", "101"),
        ("CATEGORISER_BATCH", "forty"),
        ("CATEGORISER_MAX_CALLS", "0"),
        ("CATEGORISER_MAX_CALLS", "1.5"),
        ("CATEGORISER_LOCATION", ""),
        ("CATEGORISER_LOCATION", "eu/../x"),
    ],
)
def test_a_bad_categoriser_setting_stops_startup(name: str, bad: str) -> None:
    out = _run(f"print(settings.{name})", **{name: bad})
    assert out.returncode != 0
    assert name in out.stderr
    assert "ImproperlyConfigured" in out.stderr


@pytest.mark.parametrize(
    "env", [{"APNS_KEY_ID": "K"}, {"APNS_TEAM_ID": "T"}, {"APNS_TOPIC": "x", "APNS_KEY_ID": "K"}]
)
def test_apns_key_id_without_team_id_or_the_reverse_stops_startup(env: dict[str, str]) -> None:
    out = _run("print(settings.APNS_TOPIC)", **env)
    assert out.returncode != 0
    assert "APNS_KEY_ID and APNS_TEAM_ID" in out.stderr


def test_apns_topic_alone_is_the_normal_off_state() -> None:
    out = _run("print(settings.APNS_TOPIC)", APNS_TOPIC="io.example.app")
    assert out.returncode == 0, out.stderr
    assert out.stdout.split() == ["io.example.app"]


def test_apns_ids_both_set_start_up() -> None:
    out = _run("print(settings.APNS_KEY_ID)", APNS_KEY_ID="K", APNS_TEAM_ID="T")
    assert out.returncode == 0, out.stderr
