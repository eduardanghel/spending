"""behind.sh, against real git repos in a temp directory.

An origin stands in for GitHub, a second clone pushes the PR branch and staging's new
commits, and a third, stale clone is the orchestrator's checkout. That proves behind.sh
fetches what it compares instead of trusting the checkout.
"""

import os
import subprocess
from pathlib import Path

BEHIND = Path(__file__).resolve().parents[2] / "pipeline" / "scripts" / "behind.sh"

ENV = {
    "PATH": os.environ["PATH"],
    "HOME": "/nonexistent",
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_AUTHOR_NAME": "Test",
    "GIT_AUTHOR_EMAIL": "test@example.com",
    "GIT_COMMITTER_NAME": "Test",
    "GIT_COMMITTER_EMAIL": "test@example.com",
}


def _git(cwd: Path, *args: str) -> str:
    out = subprocess.run(
        ["git", *args], cwd=cwd, env=ENV, capture_output=True, text=True, check=True
    )
    return out.stdout.strip()


def _commit(repo: Path, path: str, text: str) -> str:
    f = repo / path
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(text)
    _git(repo, "add", path)
    _git(repo, "commit", "-q", "-m", f"Change {path}")
    return _git(repo, "rev-parse", "HEAD")


def _repos(tmp_path: Path) -> tuple[Path, Path, str]:
    """(the PR author's clone, the orchestrator's stale clone, the PR head)."""
    origin = tmp_path / "origin.git"
    _git(tmp_path, "init", "-q", "--bare", "-b", "staging", str(origin))
    # GitHub serves any commit by SHA. A local origin has to be told to.
    _git(origin, "config", "uploadpack.allowAnySHA1InWant", "true")
    work = tmp_path / "work"
    _git(tmp_path, "clone", "-q", str(origin), str(work))
    _git(work, "checkout", "-q", "-b", "staging")
    _commit(work, "ledger/models.py", "v1\n")
    _git(work, "push", "-q", "origin", "staging")
    orch = tmp_path / "orch"
    _git(tmp_path, "clone", "-q", "-b", "staging", str(origin), str(orch))
    _git(work, "checkout", "-q", "-b", "claude/issue-1")
    head = _commit(work, "ledger/rules.py", "rule\n")
    _git(work, "push", "-q", "origin", "claude/issue-1")
    _git(work, "checkout", "-q", "staging")
    return work, orch, head


def _behind(orch: Path, head: str) -> str:
    out = subprocess.run(
        [str(BEHIND), head], cwd=orch, env=ENV, capture_output=True, text=True, check=True
    )
    return out.stdout.strip()


def test_current_when_branch_contains_staging(tmp_path: Path) -> None:
    _, orch, head = _repos(tmp_path)
    assert _behind(orch, head) == "current"


def test_behind_ignores_workflow_only_commits(tmp_path: Path) -> None:
    # The workflow token can't push a rebase that brings in workflow changes, and they
    # can't change what the app does, so they don't make a branch behind.
    work, orch, head = _repos(tmp_path)
    _commit(work, ".github/workflows/ci.yml", "on: push\n")
    _commit(work, ".github/workflows/scripts/x.sh", "echo\n")
    _git(work, "push", "-q", "origin", "staging")
    assert _behind(orch, head) == "current"


def test_behind_when_app_changed(tmp_path: Path) -> None:
    work, orch, head = _repos(tmp_path)
    _commit(work, ".github/workflows/ci.yml", "on: push\n")
    _commit(work, "ledger/models.py", "v2\n")
    _git(work, "push", "-q", "origin", "staging")
    assert _behind(orch, head) == "behind"


def test_behind_when_one_commit_mixes_workflows_and_app(tmp_path: Path) -> None:
    work, orch, head = _repos(tmp_path)
    (work / ".github" / "workflows").mkdir(parents=True)
    (work / ".github" / "workflows" / "ci.yml").write_text("on: push\n")
    (work / "ledger" / "models.py").write_text("v2\n")
    _git(work, "add", "-A")
    _git(work, "commit", "-q", "-m", "Both")
    _git(work, "push", "-q", "origin", "staging")
    assert _behind(orch, head) == "behind"


def test_behind_when_a_merge_carries_app_changes(tmp_path: Path) -> None:
    # A merge on staging brings in a workflow-only branch and changes an app file itself.
    # The log lists only the branch's workflow commit; the tree shows the app change.
    work, orch, head = _repos(tmp_path)
    _git(work, "checkout", "-q", "-b", "workflows")
    _commit(work, ".github/workflows/ci.yml", "on: push\n")
    _git(work, "checkout", "-q", "staging")
    _git(work, "merge", "-q", "--no-ff", "--no-commit", "workflows")
    (work / "ledger" / "models.py").write_text("v2\n")
    _git(work, "add", "-A")
    _git(work, "commit", "-q", "-m", "Merge workflows")
    _git(work, "push", "-q", "origin", "staging")
    assert _behind(orch, head) == "behind"


def test_behind_when_an_app_file_moves_into_workflows(tmp_path: Path) -> None:
    # Rename detection would list only the new path, under .github/workflows/.
    work, orch, head = _repos(tmp_path)
    (work / ".github" / "workflows").mkdir(parents=True)
    _git(work, "mv", "ledger/models.py", ".github/workflows/models.py")
    _git(work, "commit", "-q", "-m", "Move")
    _git(work, "push", "-q", "origin", "staging")
    assert _behind(orch, head) == "behind"


def test_unknown_head_fails(tmp_path: Path) -> None:
    # No answer at all is better than a wrong "current".
    _, orch, _ = _repos(tmp_path)
    out = subprocess.run([str(BEHIND), "0" * 40], cwd=orch, env=ENV, capture_output=True, text=True)
    assert out.returncode != 0
    assert out.stdout.strip() == ""


def test_quoted_workflow_paths_are_still_workflow_only(tmp_path: Path) -> None:
    # git quotes unusual paths ("\303\251", "a\"b"), which would hide the directory prefix.
    work, orch, head = _repos(tmp_path)
    _commit(work, ".github/workflows/café.yml", "on: push\n")
    _commit(work, '.github/workflows/a"b.yml', "on: push\n")
    _git(work, "push", "-q", "origin", "staging")
    assert _behind(orch, head) == "current"


def test_branch_gitattributes_are_ignored(tmp_path: Path) -> None:
    # Attributes in the checked-out tree don't change which files staging changed.
    work, orch, head = _repos(tmp_path)
    (orch / ".gitattributes").write_text("* -diff merge=union filter=x\n")
    _commit(work, "ledger/models.py", "v2\n")
    _git(work, "push", "-q", "origin", "staging")
    assert _behind(orch, head) == "behind"
    attrs = Path(_git(orch, "rev-parse", "--git-common-dir"))
    if not attrs.is_absolute():
        attrs = orch / attrs
    assert "!filter" in (attrs / "info" / "attributes").read_text()
