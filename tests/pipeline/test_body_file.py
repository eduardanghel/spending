"""body_file.py, and every Python script that hands gh a body through it.

Linux refuses any one argument over 128 KiB (MAX_ARG_STRLEN), so a body passed as
`--body TEXT` fails with "Argument list too long" once it's that big. Each test here runs
the script's own code against a fake gh that is a real executable on PATH, so a body
passed on the command line would fail at exec, as it would on the runner.
"""

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

SCRIPTS = Path(__file__).resolve().parents[2] / "pipeline/scripts"
# Over Linux's 128 KiB cap on one argument, in characters and so in bytes too.
BIG = ("A long agent-written line that keeps going and going. " * 2600)[: 140 * 1024] + "."

# Records each call, with the text of any --body-file, and answers what the scripts read.
FAKE_GH = r"""#!/usr/bin/env python3
import json, os, sys
args = sys.argv[1:]
call = {"args": args}
if "--body-file" in args:
    with open(args[args.index("--body-file") + 1], encoding="utf-8") as f:
        call["body_file"] = f.read()
with open(os.environ["FAKE_CALLS"], "a", encoding="utf-8") as f:
    f.write(json.dumps(call) + "\n")
if args[:2] == ["issue", "create"]:
    print("https://github.com/o/r/issues/77")
elif args[:2] == ["issue", "list"] or args[:1] == ["api"]:
    print("[]")
elif args[:2] == ["issue", "view"]:
    tracker = os.environ.get("FAKE_TRACKER", "")
    body = open(tracker, encoding="utf-8").read() if tracker else ""
    print(json.dumps({"labels": [], "comments": [], "body": body}))
elif args[:2] == ["issue", "edit"] and os.environ.get("FAKE_TRACKER") and "body_file" in call:
    with open(os.environ["FAKE_TRACKER"], "w", encoding="utf-8") as f:
        f.write(call["body_file"])
"""


def _load(name: str, file: str | None = None) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / (file or f"{name}.py"))
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def fake_gh(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A fake gh first on PATH. Returns the file its calls are recorded in."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "gh").write_text(FAKE_GH)
    (bin_dir / "gh").chmod(0o755)
    calls = tmp_path / "calls.jsonl"
    calls.touch()
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_CALLS", str(calls))
    monkeypatch.setenv("GITHUB_REPOSITORY", "o/r")
    monkeypatch.setenv("RETRY_SLEEP", "0")
    return calls


def _calls(path: Path) -> list[dict[str, Any]]:
    return [json.loads(ln) for ln in path.read_text().splitlines()]


def _bodies(path: Path) -> list[str]:
    """The text of every --body-file passed, after checking nothing went as --body."""
    calls = _calls(path)
    for c in calls:
        assert "--body" not in c["args"], c["args"][:2]
    return [str(c["body_file"]) for c in calls if "body_file" in c]


def test_the_exec_really_fails_for_a_body_on_the_command_line(fake_gh: Path) -> None:
    # Guards every test below: if this exec didn't fail, they would prove nothing.
    with pytest.raises(OSError, match="Argument list too long"):
        subprocess.run(["gh", "issue", "comment", "1", "--body", BIG], check=False)


def test_body_file_holds_the_text_and_is_removed_after() -> None:
    body_file = _load("body_file").body_file
    with body_file("héllo\nwörld") as path:
        assert Path(path).read_text(encoding="utf-8") == "héllo\nwörld"
    assert not Path(path).exists()


def test_body_file_is_removed_when_the_call_fails() -> None:
    body_file = _load("body_file").body_file
    with pytest.raises(RuntimeError), body_file("x") as path:
        raise RuntimeError
    assert not Path(path).exists()


def test_apply_plan_writes_a_big_body_from_a_file(fake_gh: Path, tmp_path: Path) -> None:
    plan = tmp_path / "plan.json"
    issue = {"key": "M9-1", "title": "Big", "body": BIG, "human": True}
    plan.write_text(json.dumps({"milestone": "M9 Big", "issues": [issue], "retire": []}))
    _load("apply_plan", "apply-plan.py").main(str(plan))
    bodies = _bodies(fake_gh)
    assert any(b.startswith(BIG) and "<!-- plan-key: M9-1 -->" in b for b in bodies)


def test_apply_plan_retires_with_a_big_reason(fake_gh: Path, tmp_path: Path) -> None:
    plan = tmp_path / "plan.json"
    plan.write_text(
        json.dumps({"milestone": "M9 Big", "issues": [], "retire": [{"issue": 5, "reason": BIG}]})
    )
    _load("apply_plan", "apply-plan.py").main(str(plan))
    assert any(BIG in b for b in _bodies(fake_gh))


def test_apply_triage_creates_an_issue_with_a_big_body(
    fake_gh: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tracker = tmp_path / "tracker.md"
    tracker.write_text("Follow-ups.\n\n- [ ] One thing (from #1)\n")
    monkeypatch.setenv("FAKE_TRACKER", str(tracker))
    monkeypatch.setenv("TRIAGE_ITEMS", "1")
    result = tmp_path / "result.json"
    triage = [{"item": 1, "decision": "promoted", "where": "Big", "reason": "r"}]
    result.write_text(json.dumps({"triage": triage, "followups": [{"title": "Big", "body": BIG}]}))
    assert _load("apply_triage", "apply-triage.py").main(str(result), "88", "https://run") == 0
    assert any(b.startswith(BIG) for b in _bodies(fake_gh))


def test_pipeline_bug_comments_a_big_error(fake_gh: Path) -> None:
    pipeline_bug = _load("pipeline_bug")
    pipeline_bug.reopen("o/r", "12", "https://run", BIG)
    assert any(BIG in b for b in _bodies(fake_gh))


def test_pipeline_bug_creates_a_big_bug(fake_gh: Path) -> None:
    pipeline_bug = _load("pipeline_bug")
    assert pipeline_bug.create_bug("o/r", "Pipeline: x failed", BIG, "x: y") == "77"
    assert BIG in _bodies(fake_gh)


def test_pipeline_bug_still_comments_with_a_big_body(fake_gh: Path) -> None:
    pipeline_bug = _load("pipeline_bug")
    pipeline_bug.mark_waiting("o/r", BIG[:10], "12")
    pipeline_bug.join_bug("o/r", "12", BIG[:10])
    assert len(_bodies(fake_gh)) == 2


def test_hold_comments_a_big_body(fake_gh: Path) -> None:
    _load("hold").run(("comment", "pr/5", BIG), "o/r")
    assert _bodies(fake_gh) == [BIG]


@pytest.mark.parametrize(
    "script",
    ["collect-followups.py", "apply-plan.py", "apply-triage.py", "hold.py", "pipeline_bug.py"],
)
def test_each_script_loads_body_file_under_python_isolated(fake_gh: Path, script: str) -> None:
    # The scripts run as `python3 -I`, which leaves their directory off sys.path, so each
    # must load body_file by path. run_path doesn't run main, so this only loads them.
    code = f"import runpy; runpy.run_path({str(SCRIPTS / script)!r})"
    proc = subprocess.run(
        [sys.executable, "-I", "-c", code], capture_output=True, text=True, timeout=30, check=False
    )
    assert proc.returncode == 0, proc.stderr
