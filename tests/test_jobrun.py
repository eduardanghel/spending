import os
import socket
import subprocess
import sys
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import pytest
from django.core import management
from django.core.management import BaseCommand, CommandError

from spending import jobrun


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class QuitServer:
    def __init__(self) -> None:
        self.posts: list[str] = []
        posts = self.posts

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                posts.append(self.path)
                self.send_response(200)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *args: Any) -> None:
                pass

        self.httpd = HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_port}/quitquitquit"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


@pytest.fixture
def quit_server(monkeypatch: pytest.MonkeyPatch) -> Iterator[QuitServer]:
    server = QuitServer()
    monkeypatch.setenv("CLOUD_SQL_PROXY_QUIT_URL", server.url)
    yield server
    server.close()


class FailCommand(BaseCommand):
    def handle(self, *args: Any, **options: Any) -> None:
        raise CommandError("x", returncode=3)


class BoomCommand(BaseCommand):
    def handle(self, *args: Any, **options: Any) -> None:
        raise RuntimeError("boom")


@pytest.fixture
def test_commands(monkeypatch: pytest.MonkeyPatch) -> None:
    real_get = management.get_commands
    real_load = management.load_command_class
    classes: dict[str, type[BaseCommand]] = {
        "jobrun_test_fail": FailCommand,
        "jobrun_test_boom": BoomCommand,
    }

    def get_commands() -> dict[str, str]:
        return {**real_get(), **dict.fromkeys(classes, "tests")}

    def load_command_class(app_name: str, name: str) -> BaseCommand:
        if name in classes:
            return classes[name]()
        return real_load(app_name, name)

    monkeypatch.setattr(management, "get_commands", get_commands)
    monkeypatch.setattr(management, "load_command_class", load_command_class)


def test_wait_for_port_true_when_listening() -> None:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        s.listen()
        assert jobrun.wait_for_port("127.0.0.1", s.getsockname()[1], 2.0) is True


def test_wait_for_port_false_after_timeout() -> None:
    assert jobrun.wait_for_port("127.0.0.1", _free_port(), 0.3) is False


def test_exit_code_passthrough(test_commands: None) -> None:
    assert jobrun.main(["check"]) == 0
    assert jobrun.main(["jobrun_test_fail"]) == 3


def test_unexpected_exception_returns_1(test_commands: None) -> None:
    assert jobrun.main(["jobrun_test_boom"]) == 1


def test_sidecar_quit_only_after_success(
    quit_server: QuitServer, monkeypatch: pytest.MonkeyPatch, test_commands: None
) -> None:
    # The first container to exit decides the task's outcome, so a failing job
    # must exit before the sidecar does. Only a success asks the sidecar to quit.
    monkeypatch.setenv("CLOUD_SQL_PROXY", "1")
    assert jobrun.main(["check"]) == 0
    assert quit_server.posts == ["/quitquitquit"]
    assert jobrun.main(["jobrun_test_fail"]) == 3
    assert jobrun.main(["jobrun_test_boom"]) == 1
    assert quit_server.posts == ["/quitquitquit"]


def test_proxy_never_up_exits_2_without_quitting(
    quit_server: QuitServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CLOUD_SQL_PROXY", "1")
    monkeypatch.setattr(jobrun, "PROXY_PORT", _free_port())
    monkeypatch.setattr(jobrun, "PROXY_WAIT_S", 0.3)
    assert jobrun.main(["check"]) == 2
    assert quit_server.posts == []


def test_no_proxy_mode_skips_wait_and_quit(
    quit_server: QuitServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("CLOUD_SQL_PROXY", raising=False)
    monkeypatch.setattr(jobrun, "PROXY_PORT", _free_port())
    monkeypatch.setattr(jobrun, "PROXY_WAIT_S", 0.3)
    assert jobrun.main(["check"]) == 0
    assert quit_server.posts == []


def test_quit_sidecar_swallows_errors() -> None:
    jobrun.quit_sidecar(f"http://127.0.0.1:{_free_port()}/quitquitquit")


def test_system_exit_codes(monkeypatch: pytest.MonkeyPatch) -> None:
    for raised, expected in [(None, 0), (4, 4), ("bad", 1)]:

        def fake(argv: list[str], raised: Any = raised) -> None:
            raise SystemExit(raised)

        monkeypatch.setattr(management, "execute_from_command_line", fake)
        assert jobrun.main(["x"]) == expected


def test_jobrun_pytest_returns_failure_code(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CLOUD_SQL_PROXY", raising=False)
    (tmp_path / "test_inner_fail.py").write_text("def test_x():\n    assert False\n")
    args = ["-p", "no:cacheprovider", "--rootdir", str(tmp_path)]
    assert jobrun.main(["pytest", *args, str(tmp_path / "test_inner_fail.py")]) == 1


def _run_jobrun_pytest(tmp_path: Any, body: str) -> int:
    """Run `python -m spending.jobrun pytest <file>` the way the Cloud Run job does."""
    test_file = tmp_path / "test_inner.py"
    test_file.write_text(body)
    env = {
        k: v for k, v in os.environ.items() if k not in {"CLOUD_SQL_PROXY", "PYTEST_CURRENT_TEST"}
    }
    env["CLOUD_SQL_PROXY_QUIT_URL"] = f"http://127.0.0.1:{_free_port()}/quitquitquit"
    result = subprocess.run(  # noqa: S603
        [
            sys.executable,
            "-m",
            "spending.jobrun",
            "pytest",
            "-c",
            os.devnull,
            "-p",
            "no:cacheprovider",
            "--rootdir",
            str(tmp_path),
            str(test_file),
        ],
        cwd=Path(__file__).resolve().parents[1],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    return result.returncode


def test_pytest_failure_exits_non_zero(tmp_path: Any) -> None:
    assert _run_jobrun_pytest(tmp_path, "def test_x():\n    assert False\n") != 0


def test_pytest_success_exits_zero(tmp_path: Any) -> None:
    assert _run_jobrun_pytest(tmp_path, "def test_x():\n    assert True\n") == 0
