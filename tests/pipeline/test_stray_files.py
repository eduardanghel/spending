"""stray-files.sh, against a real git repo in a temp directory.

Agents end a run by committing everything with `git add -A`, so a junk file in the repo
root would land in the PR. The guard lists untracked root entries that .gitignore doesn't
cover, so the agent sees them before that commit.
"""

import os
import subprocess
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / "pipeline" / "scripts" / "stray-files.sh"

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


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=cwd, env=ENV, capture_output=True, check=True)


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    (repo / "app").mkdir(parents=True)
    (repo / ".gitignore").write_text("__pycache__/\n.agent/\n*.pyc\n")
    (repo / "README").write_text("tracked\n")
    (repo / "app" / "models.py").write_text("tracked\n")
    _git(repo, "init", "-q")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "Start")
    return repo


def _run(cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run([str(SCRIPT)], cwd=cwd, env=ENV, capture_output=True, text=True)


def test_clean_repo_passes_silently(tmp_path: Path) -> None:
    result = _run(_repo(tmp_path))
    assert (result.returncode, result.stdout) == (0, "")


def test_flags_a_new_untracked_root_file(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    # The name the commit-msg hook used to leave behind: newlines and all.
    (repo / "Commits).\n\nRefs:) are allowed after the body.\n").write_text("")
    (repo / "scratch").mkdir()
    (repo / "scratch" / "notes.txt").write_text("x")
    result = _run(repo / "app")  # from a subdirectory, it still checks the root
    assert result.returncode == 1
    assert "'Commits).\\n\\nRefs:) are allowed after the body.\\n'" in result.stdout
    assert "scratch/" in result.stdout


def test_ignores_gitignored_and_non_root_files(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    (repo / "__pycache__").mkdir()
    (repo / "__pycache__" / "gunicorn.conf.cpython-313.pyc").write_text("")
    (repo / ".agent").mkdir()
    (repo / ".agent" / "task.json").write_text("{}")
    (repo / "stale.pyc").write_text("")
    (repo / "empty").mkdir()  # git can't commit an empty directory
    (repo / "only_ignored").mkdir()
    (repo / "only_ignored" / "x.pyc").write_text("")
    (repo / "app" / "new_module.py").write_text("")  # new work in an app, not the root
    (repo / "README").write_text("changed\n")  # tracked, so never a stray
    result = _run(repo)
    assert (result.returncode, result.stdout) == (0, "")
