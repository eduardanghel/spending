"""gh_retry.call: retries a passing failure, stops at once on an expected one, and is loud
when gh keeps failing.

The module runs the gh it finds on PATH, so each test puts a fake gh first on PATH. The
fake logs its arguments and prints a line; flaky_gh wraps it to fail a set number of times.
"""

import importlib.util
import json
import os
from pathlib import Path
from types import ModuleType

import pytest

from tests.pipeline.flaky_gh import ERROR, make_flaky

SCRIPT = Path(__file__).resolve().parents[2] / "pipeline/scripts/gh_retry.py"

FAKE_GH = r"""#!/usr/bin/env python3
import json, os, sys
with open(os.environ["FAKE_LOG"], "a") as f:
    f.write(json.dumps(sys.argv[1:]) + "\n")
print("  answered  ")
"""

# What gh says when an issue edit removes a label the issue doesn't have.
NOT_FOUND = "'held' not found"
EXPECTED = r"'held' not found"


@pytest.fixture
def gh_retry() -> ModuleType:
    spec = importlib.util.spec_from_file_location("gh_retry", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def bin_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    d = tmp_path / "bin"
    d.mkdir()
    (d / "gh").write_text(FAKE_GH)
    (d / "gh").chmod(0o755)
    log = tmp_path / "calls.log"
    log.touch()
    monkeypatch.setenv("FAKE_LOG", str(log))
    monkeypatch.setenv("PATH", f"{d}:{os.environ['PATH']}")
    monkeypatch.setenv("RETRY_SLEEP", "0")
    return d


def _calls(bin_dir: Path) -> list[list[str]]:
    """The calls that got through to the fake gh, past any failing wrappers."""
    lines = (bin_dir.parent / "calls.log").read_text().splitlines()
    return [json.loads(line) for line in lines]


EDIT = ("issue", "edit", "7", "--remove-label", "held")


def test_success_on_the_first_try(
    gh_retry: ModuleType, bin_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert gh_retry.call("test", *EDIT) == "answered"
    assert _calls(bin_dir) == [list(EDIT)]
    assert capsys.readouterr().err == ""


def test_a_passing_failure_is_tried_again(
    gh_retry: ModuleType, bin_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    counter = make_flaky(bin_dir, "issue edit", 2)
    assert gh_retry.call("test", *EDIT) == "answered"
    assert counter.read_text() == "0"
    assert _calls(bin_dir) == [list(EDIT)]
    # Each failed try says what gh said, without the rest of the command.
    err = capsys.readouterr().err.splitlines()
    assert err == [f"test: gh issue edit failed: {ERROR}"] * 2


def test_an_expected_answer_on_the_first_try_is_raised_at_once(
    gh_retry: ModuleType, bin_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    counter = make_flaky(bin_dir, "issue edit", 99, error=NOT_FOUND)
    with pytest.raises(gh_retry.GhExpected) as raised:
        gh_retry.call("test", *EDIT, expected=EXPECTED)
    assert str(raised.value) == NOT_FOUND
    assert counter.read_text() == "98"  # one try, no retry
    assert _calls(bin_dir) == []
    assert capsys.readouterr().err == ""  # not printed as an error


def test_a_502_then_an_expected_answer_raises_the_expected_answer(
    gh_retry: ModuleType, bin_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # The inner wrapper answers "not found" once; the outer one puts a 502 in front of it.
    not_found = make_flaky(bin_dir, "issue edit", 1, error=NOT_FOUND)
    bad_gateway = make_flaky(bin_dir, "issue edit", 1)
    with pytest.raises(gh_retry.GhExpected) as raised:
        gh_retry.call("test", *EDIT, expected=EXPECTED)
    assert str(raised.value) == NOT_FOUND
    assert (bad_gateway.read_text(), not_found.read_text()) == ("0", "0")
    assert _calls(bin_dir) == []  # stopped on the expected answer, no third try
    # The 502 was a real failure and says so; the expected answer doesn't.
    assert capsys.readouterr().err.splitlines() == [f"test: gh issue edit failed: {ERROR}"]


def test_an_unexpected_failure_fails_loudly_after_every_try(
    gh_retry: ModuleType, bin_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    counter = make_flaky(bin_dir, "issue edit", 99)
    # An `expected` that doesn't match gh's message changes nothing.
    with pytest.raises(gh_retry.GhFailed) as raised:
        gh_retry.call("test", *EDIT, expected=EXPECTED)
    assert isinstance(raised.value, SystemExit)  # uncaught, the script exits non-zero
    assert str(raised.value) == f"test: gh issue edit failed: {ERROR}"
    assert counter.read_text() == str(99 - gh_retry.TRIES)
    assert _calls(bin_dir) == []
    assert len(capsys.readouterr().err.splitlines()) == gh_retry.TRIES


def test_retry_false_tries_once(gh_retry: ModuleType, bin_dir: Path) -> None:
    counter = make_flaky(bin_dir, "issue create", 99)
    with pytest.raises(gh_retry.GhFailed):
        gh_retry.call("test", "issue", "create", "--title", "x", retry=False)
    assert counter.read_text() == "98"


def test_caller_fills_in_the_name_and_passes_expected(
    gh_retry: ModuleType, bin_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    make_flaky(bin_dir, "issue edit", 1, error=NOT_FOUND)
    make_flaky(bin_dir, "issue edit", 1)
    gh = gh_retry.caller("apply-plan")
    with pytest.raises(gh_retry.GhExpected):
        gh(*EDIT, expected=EXPECTED)
    assert capsys.readouterr().err.startswith("apply-plan: gh issue edit failed")
