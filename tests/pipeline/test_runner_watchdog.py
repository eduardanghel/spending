"""runner-watchdog.sh: tell Eddie when a pool of the runner box has stopped taking jobs.

The workflow token can't list runners, so the script reads the queue instead, one pool at a
time. A pool counts as down when one of its jobs has waited over 2 hours and none of its
jobs is running.
It's run here against a fake gh that serves runs, jobs and issues from a JSON file and
records what the script posts.
"""

import json
import os
import subprocess
from pathlib import Path
from typing import Any

SCRIPT = Path(__file__).resolve().parents[2] / "pipeline" / "scripts" / "runner-watchdog.sh"
NOW = 1_800_000_000  # 2027-01-15T08:00:00Z
HOUR = 3600

FAKE_GH = r"""#!/usr/bin/env python3
import json, os, re, subprocess, sys
args = sys.argv[1:]
state = json.load(open(os.environ["FAKE_STATE"]))
log = open(os.environ["FAKE_LOG"], "a")

def opt(name):
    return args[args.index(name) + 1] if name in args else None

def body():
    # Bodies go as files: a body on the command line could hit Linux's 128 KiB cap.
    if "--body" in args:
        sys.exit("fake gh: a body was passed on the command line")
    return open(opt("--body-file"), encoding="utf-8").read()

def out(data):
    expr = opt("--jq")
    text = json.dumps(data)
    if expr is None:
        print(text)
    else:
        sys.stdout.write(subprocess.run(["jq", "-r", expr], input=text, text=True,
                                        capture_output=True, check=True).stdout)

if args[0] == "api":
    path = [a for a in args[1:] if a.startswith("repos/")][0]
    if m := re.search(r"/actions/runs/(\d+)/jobs", path):
        out({"jobs": state["jobs"].get(m.group(1), [])})
    elif m := re.search(r"/actions/runs\?status=(\w+)", path):
        log.write(json.dumps(["runs", path]) + "\n")
        out({"workflow_runs": [{"id": i} for i in state["runs"].get(m.group(1), [])]})
    else:
        sys.exit(f"fake gh: unexpected api {path}")
elif args[:2] == ["issue", "list"]:
    label = opt("--label")
    out([i for i in state["issues"] if label in i["labels"]])
elif args[:2] == ["issue", "view"]:
    n = int(args[2])
    out(next(i for i in state["issues"] if i["number"] == n))
elif args[:2] == ["issue", "comment"]:
    log.write(json.dumps(["comment", int(args[2]), body()]) + "\n")
elif args[:2] == ["issue", "create"]:
    labels = [args[i + 1] for i, a in enumerate(args) if a == "--label"]
    log.write(json.dumps(["create", opt("--title"), labels, body()]) + "\n")
    print("https://github.com/o/r/issues/99")
elif args[:2] == ["label", "create"]:
    pass
else:
    sys.exit(f"fake gh: unexpected call {args}")
"""


def _iso(t: int) -> str:
    return subprocess.run(
        ["jq", "-rn", f"{t} | todate"], capture_output=True, text=True, check=True
    ).stdout.strip()


def _job(
    job_id: int, status: str, age_hours: float, labels: list[str] | None = None
) -> dict[str, Any]:
    return {
        "id": job_id,
        "status": status,
        "labels": labels if labels is not None else ["self-hosted", "spending", "control"],
        "created_at": _iso(NOW - int(age_hours * HOUR)),
        "html_url": f"https://github.com/o/r/actions/runs/1/job/{job_id}",
    }


def _run(
    tmp_path: Path,
    jobs: dict[str, list[dict[str, Any]]],
    runs: dict[str, list[int]],
    issues: list[dict[str, Any]] | None = None,
) -> list[list[Any]]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "gh").write_text(FAKE_GH)
    (bin_dir / "gh").chmod(0o755)
    state = tmp_path / "state.json"
    state.write_text(json.dumps({"runs": runs, "jobs": jobs, "issues": issues or []}))
    log = tmp_path / "log.jsonl"
    log.touch()
    proc = subprocess.run(
        [str(SCRIPT)],
        capture_output=True,
        text=True,
        timeout=30,
        env={
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "FAKE_STATE": str(state),
            "FAKE_LOG": str(log),
            "GITHUB_REPOSITORY": "o/r",
            "NOW": str(NOW),
        },
    )
    assert proc.returncode == 0, proc.stderr
    return [json.loads(line) for line in log.read_text().splitlines()]


def _posts(calls: list[list[Any]]) -> list[list[Any]]:
    return [c for c in calls if c[0] in ("comment", "create")]


def test_down_opens_an_issue_for_eddie(tmp_path: Path) -> None:
    calls = _run(tmp_path, {"1": [_job(11, "queued", 3)]}, {"queued": [1]})
    [post] = _posts(calls)
    assert post[0] == "create"
    assert post[1] == "Runner box is down"
    assert sorted(post[2]) == ["needs-human", "pipeline"]
    assert "@eduardanghel" in post[3]
    assert "<!-- runner-down: control 11 -->" in post[3]
    assert "actions/runs/1/job/11" in post[3]
    assert "54.39.28.209" in post[3]
    assert "systemctl status spending-runner" in post[3]
    assert "journalctl -u spending-runner" in post[3]
    assert "OVH control panel" in post[3]


def test_only_old_queued_runs_are_listed(tmp_path: Path) -> None:
    calls = _run(tmp_path, {}, {})
    [queued] = [c[1] for c in calls if c[0] == "runs" and "status=queued" in c[1]]
    assert f"created=%3C{_iso(NOW - 2 * HOUR)}" in queued


def test_down_comments_on_an_open_pipeline_issue(tmp_path: Path) -> None:
    issues = [
        {"number": 5, "title": "Pipeline: something else", "labels": ["pipeline"]},
        {"number": 7, "title": "Runner box is down", "labels": ["pipeline"]},
        {"number": 8, "title": "Unrelated", "labels": ["bug"]},
    ]
    for i in issues:
        i.update(body="", comments=[])
    calls = _run(tmp_path, {"1": [_job(11, "queued", 3)]}, {"queued": [1]}, issues)
    [post] = _posts(calls)
    assert post[:2] == ["comment", 7]
    assert "@eduardanghel" in post[2]
    assert "<!-- runner-down: control 11 -->" in post[2]


def test_any_pipeline_issue_will_do(tmp_path: Path) -> None:
    issues = [{"number": 5, "title": "Pipeline: x", "labels": ["pipeline"], "body": ""}]
    issues[0]["comments"] = []
    calls = _run(tmp_path, {"1": [_job(11, "queued", 3)]}, {"queued": [1]}, issues)
    [post] = _posts(calls)
    assert post[:2] == ["comment", 5]


def test_down_is_reported_once(tmp_path: Path) -> None:
    issues = [
        {
            "number": 7,
            "title": "Runner box is down",
            "labels": ["pipeline", "needs-human"],
            "body": "",
            "comments": [{"body": "earlier\n<!-- runner-down: control 11 -->"}],
        }
    ]
    jobs = {"1": [_job(11, "queued", 6)], "2": [_job(12, "queued", 4)]}
    calls = _run(tmp_path, jobs, {"queued": [1, 2]}, issues)
    assert _posts(calls) == []


def test_marker_in_the_opening_body_counts(tmp_path: Path) -> None:
    issues = [
        {
            "number": 99,
            "title": "Runner box is down",
            "labels": ["pipeline", "needs-human"],
            "body": "@eduardanghel ...\n<!-- runner-down: control 11 -->",
            "comments": [],
        }
    ]
    calls = _run(tmp_path, {"1": [_job(11, "queued", 3)]}, {"queued": [1]}, issues)
    assert _posts(calls) == []


def test_the_oldest_stuck_job_names_the_outage(tmp_path: Path) -> None:
    jobs = {"1": [_job(12, "queued", 3)], "2": [_job(11, "queued", 9)]}
    [post] = _posts(_run(tmp_path, jobs, {"queued": [1, 2]}))
    assert "<!-- runner-down: control 11 -->" in post[3]


def test_a_running_job_in_the_pool_means_the_pool_is_up(tmp_path: Path) -> None:
    # Every control slot busy: jobs queue, but the pool is alive.
    jobs = {
        "1": [_job(11, "queued", 3)],
        "2": [_job(21, "completed", 5), _job(22, "in_progress", 4)],
    }
    calls = _run(tmp_path, jobs, {"queued": [1], "in_progress": [2]})
    assert _posts(calls) == []


def test_a_queued_job_inside_a_running_workflow_counts(tmp_path: Path) -> None:
    # The VM died after brief: the run is in_progress, and work waits for a runner.
    jobs = {"2": [_job(21, "completed", 4), _job(22, "queued", 3)]}
    [post] = _posts(_run(tmp_path, jobs, {"in_progress": [2]}))
    assert "<!-- runner-down: control 22 -->" in post[3]


def test_young_queued_jobs_are_fine(tmp_path: Path) -> None:
    calls = _run(tmp_path, {"1": [_job(11, "queued", 1.5)]}, {"queued": [1]})
    assert _posts(calls) == []


def test_hosted_jobs_dont_count(tmp_path: Path) -> None:
    jobs = {
        "1": [_job(11, "queued", 3, ["ubuntu-latest"])],
        "2": [_job(21, "in_progress", 1, ["ubuntu-latest"])],
    }
    calls = _run(tmp_path, jobs, {"queued": [1], "in_progress": [2]})
    assert _posts(calls) == []


def test_a_hosted_job_running_doesnt_hide_an_outage(tmp_path: Path) -> None:
    jobs = {
        "1": [_job(11, "queued", 3)],
        "2": [_job(21, "in_progress", 1, ["ubuntu-latest"])],
    }
    calls = _run(tmp_path, jobs, {"queued": [1], "in_progress": [2]})
    assert len(_posts(calls)) == 1


GENERAL = ["self-hosted", "spending", "general"]
CI = ["self-hosted", "spending", "ci"]


def test_a_long_run_elsewhere_doesnt_hide_a_dead_pool(tmp_path: Path) -> None:
    # A five-hour agent work job on general is still running, but control is dead.
    jobs = {
        "1": [_job(11, "queued", 3)],
        "2": [_job(21, "in_progress", 4, GENERAL), _job(22, "queued", 3, CI)],
    }
    [post] = _posts(_run(tmp_path, jobs, {"queued": [1], "in_progress": [2]}))
    assert "<!-- runner-down: control 11 -->" in post[3]
    assert "<!-- runner-down: ci 22 -->" in post[3]
    assert "**general**" not in post[3]


def test_jobs_matching_no_pool_are_ignored(tmp_path: Path) -> None:
    jobs = {
        "1": [
            _job(11, "queued", 5, ["self-hosted", "spending"]),
            _job(12, "queued", 5, ["self-hosted", "spending", "ci", "general"]),
            _job(13, "queued", 5, ["self-hosted", "other", "control"]),
        ]
    }
    calls = _run(tmp_path, jobs, {"queued": [1]})
    assert _posts(calls) == []


def test_only_newly_down_pools_are_reported(tmp_path: Path) -> None:
    issues = [
        {
            "number": 7,
            "title": "Runner box is down",
            "labels": ["pipeline"],
            "body": "",
            "comments": [{"body": "<!-- runner-down: control 11 -->"}],
        }
    ]
    jobs = {"1": [_job(11, "queued", 6), _job(31, "queued", 3, GENERAL)]}
    [post] = _posts(_run(tmp_path, jobs, {"queued": [1]}, issues))
    assert post[:2] == ["comment", 7]
    assert "<!-- runner-down: general 31 -->" in post[2]
    assert "control 11" not in post[2]
