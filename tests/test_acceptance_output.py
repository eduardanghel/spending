"""Checks the bytes the acceptance job really writes to stdout.

Cloud Logging parses a stdout line as JSON only when the whole line is JSON. The
acceptance job runs pytest, whose progress dots share stdout, so a test that logs
for the verifier must still land its line at column 0. Asserting on a string the
test rebuilds itself can't catch that, so this runs the job's own pytest command.
"""

import json
import os
import subprocess
import sys
from pathlib import Path

from spending.logging import ERROR_EVENT_TYPE

ROOT = Path(__file__).resolve().parent.parent


def test_acceptance_error_line_is_pure_json_on_stdout() -> None:
    env = {k: v for k, v in os.environ.items() if not k.startswith("PYTEST_")}
    env.update(APP_VERSION="regress123", API_URL="http://127.0.0.1:9")
    # Same args as the acceptance job in infra/app/main.tf, narrowed to the tests
    # that need no network. The formatter test runs first, so a progress dot is
    # already on the line when the error is logged.
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-c",
            "tests/acceptance/pytest.ini",
            "tests/acceptance/test_logging.py",
            "-k",
            "test_deployed_logging_is_json or test_error_event_is_logged",
        ],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr

    marker = "acceptance-error-regress123"
    lines = [line for line in result.stdout.splitlines() if marker in line]
    entries = []
    for line in lines:
        try:
            entries.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    errors = [e for e in entries if e.get("message") == marker]
    assert len(errors) == 1, f"no pure-JSON error line on stdout; lines with marker: {lines}"
    entry = errors[0]
    assert entry["severity"] == "ERROR"
    assert "RuntimeError: acceptance test error" in entry["stack_trace"]
    assert entry["@type"] == ERROR_EVENT_TYPE
    assert entry["serviceContext"]["version"] == "regress123"
