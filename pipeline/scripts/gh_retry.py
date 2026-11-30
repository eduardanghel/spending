"""One gh call, tried again when it fails for a moment, and loud when it keeps failing.

The pipeline's Python scripts each run once per event: after a merge, a triage or a plan,
or once per orchestrator pass. A passing API error (a 502, a timeout) would otherwise lose
that run's work and say nothing about why. Each failed try prints what gh said, and when
every try has failed the script exits non-zero with gh's last message.

A call that isn't safe to repeat, such as creating an issue, passes retry=False: if a
create that failed had in fact landed, a retry would open a second issue.

A call that can fail for a known reason passes `expected`, a regex: when gh's message
matches it, GhExpected is raised at once, without a retry or an error line, and the caller
decides what that answer means.

Scripts load this by path (python3 -I leaves their directory off sys.path):
    gh = _sibling("gh_retry").caller("snapshot")
"""

import os
import re
import subprocess
import sys
import time
from collections.abc import Callable

TRIES = 4


class GhFailed(SystemExit):
    """gh kept failing. Exits non-zero with gh's message, and a caller can catch it."""


class GhExpected(Exception):
    """gh failed with the message the caller said it might. Holds gh's message."""


def call(who: str, *args: str, retry: bool = True, expected: str | None = None) -> str:
    """gh's stripped stdout for `gh ARGS`, trying up to TRIES times when retry is set."""
    cmd = ["gh", *args]  # gh is resolved from PATH on the runner
    sleep = float(os.environ.get("RETRY_SLEEP", "2"))
    error = ""
    for attempt in range(TRIES if retry else 1):
        if attempt:
            time.sleep(sleep * attempt)
        try:
            return subprocess.run(cmd, check=True, capture_output=True, text=True).stdout.strip()  # noqa: S603
        except subprocess.CalledProcessError as e:
            said = (e.stderr or "").strip()
            if expected and re.search(expected, said):
                raise GhExpected(said) from None
            # Not the whole command: an edit can carry a whole issue body.
            error = f"gh {' '.join(args[:2])} failed: {said}"
            print(f"{who}: {error}", file=sys.stderr)
    raise GhFailed(f"{who}: {error}")


def caller(who: str) -> Callable[..., str]:
    """call() with the script's name filled in, to use as the script's gh()."""

    def gh(*args: str, retry: bool = True, expected: str | None = None) -> str:
        return call(who, *args, retry=retry, expected=expected)

    return gh
