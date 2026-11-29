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
