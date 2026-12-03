"""digest-facts.sh's count of merged PRs waiting for a deploy, against the orchestrator's.

The function is run on its own, with a fake gh and git. The orchestrator's rule is in
count_undeployed (orchestrate.sh): every "(#N)" merge the merge step wrote, and every
"Merge pull request #N" unless N is a merged PR known not to be an agent PR, counting only
merges that change something a deploy ships.
"""

import importlib.util
import json
import os
import subprocess
from pathlib import Path
from typing import Any

SCRIPT = Path(__file__).resolve().parents[2] / "pipeline" / "scripts" / "digest-facts.sh"

FAKE_GH = r"""#!/usr/bin/env python3
import json, os, sys
args = sys.argv[1:]
state = json.load(open(os.environ["FAKE_STATE"]))
if args[:2] == ["run", "list"]:
    print(state["good"])
elif args[:2] == ["pr", "list"]:
    print(json.dumps(state["merged"]))
else:
    sys.exit(f"fake gh: unexpected call {args}")
"""

FAKE_GIT = r"""#!/usr/bin/env python3
import json, os, sys
args = sys.argv[1:]
state = json.load(open(os.environ["FAKE_STATE"]))
while args and args[0] == "-c":
    args = args[2:]
if args[0] in ("fetch", "cat-file"):
    sys.exit(0)
if args[0] == "log":
    print("\n".join(state["merges"]))
    sys.exit(0)
if args[0] == "diff":
    sha = [a for a in args if not a.startswith("-")][-1]
    files = state["files"].get(sha, ["ledger/views.py"])
    sep = "\0" if "-z" in args else "\n"
    sys.stdout.write("".join(f + sep for f in files))
    sys.exit(0)
sys.exit(f"fake git: unexpected call {args}")
"""


def _count(
    tmp_path: Path,
    merges: list[str],
    merged: list[dict[str, object]],
    files: dict[str, list[str]] | None = None,
) -> str:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, text in (("gh", FAKE_GH), ("git", FAKE_GIT)):
        (bin_dir / name).write_text(text)
        (bin_dir / name).chmod(0o755)
    state = tmp_path / "state.json"
    state.write_text(
        json.dumps({"good": "g1", "merges": merges, "merged": merged, "files": files or {}})
    )
    func = subprocess.run(
        ["sed", "-n", "/^undeployed() {/,/^}/p", str(SCRIPT)],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert func, "undeployed() not found"
    proc = subprocess.run(
        ["bash", "-c", f"set -euo pipefail; R=o/r\n{func}\nundeployed"],
        capture_output=True,
        text=True,
        timeout=30,
        env={"PATH": f"{bin_dir}:{os.environ['PATH']}", "FAKE_STATE": str(state)},
    )
    assert proc.returncode == 0, proc.stderr
    return proc.stdout.strip()


def test_counts_as_the_orchestrator_does(tmp_path: Path) -> None:
    merges = [
        "m1 Add the ledger (#41)",  # the merge step's own subject
        "m2 Merge pull request #42 from eduardanghel/claude/issue-7",  # Eddie, by hand
        "m3 Merge pull request #43 from someone/feature",  # a non-agent PR it knows of
        "m4 Merge pull request #44 from someone/other",  # a PR it can't place: counted
        "m5 Fix the docs (#45)",  # docs only: never deploys
        "m6 Merge branch 'x'",  # not a PR merge
    ]
    merged = [
        {"number": 42, "headRefName": "claude/issue-7"},
        {"number": 43, "headRefName": "feature"},
    ]
    files = {"m5": ["docs/spec.md", "README.md"]}
    assert _count(tmp_path, merges, merged, files) == "3"


def _tracker_warning(tmp_path: Path, trackers: list[dict[str, object]]) -> str:
    path = tmp_path / "tracker.json"
    path.write_text(json.dumps(trackers))
    func = subprocess.run(
        ["sed", "-n", "/^tracker_warning() {/,/^}/p", str(SCRIPT)],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert func, "tracker_warning() not found"
    proc = subprocess.run(
        ["bash", "-c", f"set -euo pipefail\n{func}\ntracker_warning {path}"],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    return proc.stdout.strip()


def test_a_tracker_past_the_warning_level_is_flagged(tmp_path: Path) -> None:
    # The same level collect-followups.py warns at, counted in bytes, as it counts them.
    warn = _tracker_module().WARN
    at = "£" * (warn // 2)  # two bytes each
    assert len(at.encode()) == warn
    assert _tracker_warning(tmp_path, [{"number": 9, "title": "Follow-ups", "body": at}]) == ""
    over = at + "x"
    note = _tracker_warning(tmp_path, [{"number": 9, "title": "Follow-ups", "body": over}])
    assert "#9" in note
    assert f"{warn + 1:,} bytes" in note
    other = [{"number": 9, "title": "Something else", "body": over}]
    assert _tracker_warning(tmp_path, other) == ""


def _tracker_module() -> Any:
    spec = importlib.util.spec_from_file_location("tracker", SCRIPT.with_name("tracker.py"))
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module
