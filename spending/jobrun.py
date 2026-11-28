"""Run a management command (or pytest) as a Cloud Run job, then stop the proxy sidecar.

Cloud Run jobs only finish when every container exits. The Cloud SQL Auth Proxy
sidecar never does by itself, so this wrapper always asks it to quit.
"""

import logging
import os
import socket
import sys
import time
import urllib.request

PROXY_HOST = "127.0.0.1"
PROXY_PORT = 5432
PROXY_WAIT_S = 60.0
DEFAULT_QUIT_URL = "http://127.0.0.1:9091/quitquitquit"

logger = logging.getLogger("spending.jobrun")


def wait_for_port(host: str, port: int, timeout_s: float) -> bool:
    deadline = time.monotonic() + timeout_s
    while True:
        try:
            with socket.create_connection((host, port), timeout=1.0):
                return True
        except OSError:
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.2)


def quit_sidecar(url: str) -> None:
    try:
        request = urllib.request.Request(url, data=b"", method="POST")  # noqa: S310
        with urllib.request.urlopen(request, timeout=5):  # noqa: S310
            pass
    except Exception:  # noqa: S110
        pass  # best effort: the job's own exit code matters more


def _run(argv: list[str]) -> int:
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "spending.settings")
    try:
        if argv and argv[0] == "pytest":
            import pytest

            return int(pytest.main(argv[1:]))
        from django.core import management

        management.execute_from_command_line(["manage.py", *argv])
        return 0
    except SystemExit as exc:
        code = exc.code
        if code is None:
            return 0
        if isinstance(code, int):
            return code
        return 1
    except Exception:
        logger.exception("job command failed")
        return 1


def main(argv: list[str]) -> int:
    use_proxy = os.environ.get("CLOUD_SQL_PROXY") == "1"
    try:
        if use_proxy and not wait_for_port(PROXY_HOST, PROXY_PORT, PROXY_WAIT_S):
            logger.error("Cloud SQL proxy not reachable after %.0f s", PROXY_WAIT_S)
            return 2
        return _run(argv)
    finally:
        if use_proxy:
            quit_sidecar(os.environ.get("CLOUD_SQL_PROXY_QUIT_URL", DEFAULT_QUIT_URL))


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
