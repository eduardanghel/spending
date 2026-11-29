"""rebase-clean.sh and same-commits.sh, against real git repos in a temp directory.

An origin stands in for GitHub. A second clone plays the agent and pushes the PR branch and
staging's new commits. A third, stale clone is the trusted job's checkout, where the scripts
run, so they have to fetch what they rebase instead of trusting what's checked out.
"""

import os
import subprocess
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[2] / "pipeline" / "scripts"
REBASE = SCRIPTS / "rebase-clean.sh"
SAME = SCRIPTS / "same-commits.sh"
BRANCH = "claude/issue-1"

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

LINES = "".join(f"line {i}\n" for i in range(1, 21))


def _git(cwd: Path, *args: str) -> str:
    out = subprocess.run(
        ["git", *args], cwd=cwd, env=ENV, capture_output=True, text=True, check=True
    )
    return out.stdout.strip()


def _commit(repo: Path, path: str, text: str, msg: str | None = None) -> str:
    f = repo / path
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(text)
    _git(repo, "add", path)
    _git(repo, "commit", "-q", "-m", msg or f"Change {path}")
    return _git(repo, "rev-parse", "HEAD")


def _repos(tmp_path: Path) -> tuple[Path, Path]:
    """(the agent's clone, on staging; the trusted job's stale clone)."""
    tmp_path.mkdir(parents=True, exist_ok=True)
    origin = tmp_path / "origin.git"
    _git(tmp_path, "init", "-q", "--bare", "-b", "staging", str(origin))
    work = tmp_path / "work"
    _git(tmp_path, "clone", "-q", str(origin), str(work))
    _git(work, "checkout", "-q", "-b", "staging")
    _commit(work, "ledger/models.py", LINES)
    _git(work, "push", "-q", "origin", "staging")
    job = tmp_path / "job"
    _git(tmp_path, "clone", "-q", "-b", "staging", str(origin), str(job))
    return work, job


def _branch(work: Path, *changes: tuple[str, str]) -> str:
    """Push the PR branch with one commit per (path, text), and return its head."""
    _git(work, "checkout", "-q", "-b", BRANCH)
    head = ""
    for path, text in changes:
        head = _commit(work, path, text)
    _git(work, "push", "-q", "origin", BRANCH)
    _git(work, "checkout", "-q", "staging")
    return head


def _staging(work: Path, path: str, text: str) -> str:
    sha = _commit(work, path, text)
    _git(work, "push", "-q", "origin", "staging")
    return sha


def _rebase(job: Path, head: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(REBASE), BRANCH, head], cwd=job, env=ENV, capture_output=True, text=True
    )


def _same(job: Path, old: str, new: str) -> int:
    return subprocess.run(
        [str(SAME), old, new], cwd=job, env=ENV, capture_output=True, text=True
    ).returncode


def _edit(line: int, text: str) -> str:
    return LINES.replace(f"line {line}\n", f"{text}\n")


def test_clean_rebase_prints_new_head(tmp_path: Path) -> None:
    work, job = _repos(tmp_path)
    head = _branch(work, ("ledger/rules.py", "rule\n"), ("ledger/match.py", "match\n"))
    staging = _staging(work, "ledger/views.py", "view\n")
    result = _rebase(job, head)
    assert result.returncode == 0, result.stderr
    new = result.stdout.strip()
    assert new != head
    # On top of the current staging, with both of the branch's commits and their messages.
    assert _git(job, "merge-base", "--is-ancestor", staging, new) == ""
    assert _git(job, "log", "--format=%s", f"{staging}..{new}").splitlines() == [
        "Change ledger/match.py",
        "Change ledger/rules.py",
    ]
    assert _git(job, "show", f"{new}:ledger/views.py") == "view"
    # It only rebases. The push is the workflow's, so the branch hasn't moved.
    assert _git(work, "ls-remote", "origin", BRANCH).split()[0] == head


def test_rebase_runs_no_hooks_and_keeps_fixups(tmp_path: Path) -> None:
    # Hooks come from config, and a fold would rewrite commits the review approved.
    work, job = _repos(tmp_path)
    _git(work, "checkout", "-q", "-b", BRANCH)
    _commit(work, "ledger/rules.py", "rule\n", "Add rules")
    head = _commit(work, "ledger/rules.py", "rule 2\n", "fixup! Add rules")
    _git(work, "push", "-q", "origin", BRANCH)
    _git(work, "checkout", "-q", "staging")
    _staging(work, "ledger/views.py", "view\n")
    hooks = tmp_path / "hooks"
    hooks.mkdir()
    marker = tmp_path / "hook-ran"
    for name in ("post-checkout", "post-rewrite", "pre-rebase", "post-commit"):
        (hooks / name).write_text(f"#!/bin/sh\ntouch {marker}\n")
        (hooks / name).chmod(0o755)
    _git(job, "config", "core.hooksPath", str(hooks))
    _git(job, "config", "rebase.autoSquash", "true")
    result = _rebase(job, head)
    assert result.returncode == 0, result.stderr
    assert not marker.exists()
    new = result.stdout.strip()
    subjects = _git(job, "log", "--format=%s", f"origin/staging..{new}").splitlines()
    assert subjects == ["fixup! Add rules", "Add rules"]


def test_conflict_aborts(tmp_path: Path) -> None:
    work, job = _repos(tmp_path)
    head = _branch(work, ("ledger/models.py", _edit(5, "branch")))
    _staging(work, "ledger/models.py", _edit(5, "staging"))
    result = _rebase(job, head)
    assert result.returncode == 3, result.stderr
    assert result.stdout == ""
    # Aborted: no rebase left half done, and nothing changed in the checkout.
    git_dir = Path(_git(job, "rev-parse", "--absolute-git-dir"))
    assert not (git_dir / "rebase-merge").exists()
    assert not (git_dir / "rebase-apply").exists()
    assert _git(job, "status", "--porcelain") == ""


def test_already_current(tmp_path: Path) -> None:
    work, job = _repos(tmp_path)
    head = _branch(work, ("ledger/rules.py", "rule\n"))
    result = _rebase(job, head)
    assert result.returncode == 4, result.stderr
    assert result.stdout == ""


def test_lease_refuses_if_branch_moved(tmp_path: Path) -> None:
    work, job = _repos(tmp_path)
    head = _branch(work, ("ledger/rules.py", "rule\n"))
    _staging(work, "ledger/views.py", "view\n")

    # The branch moved before the job looked: the head it was asked about is stale.
    _git(work, "checkout", "-q", BRANCH)
    moved = _commit(work, "ledger/match.py", "match\n")
    _git(work, "push", "-q", "origin", BRANCH)
    _git(work, "checkout", "-q", "staging")
    result = _rebase(job, head)
    assert result.returncode == 6, result.stderr
    assert result.stdout == ""

    # The branch moves after the rebase: the workflow's leased push refuses to overwrite it.
    result = _rebase(job, moved)
    assert result.returncode == 0, result.stderr
    new = result.stdout.strip()
    _git(work, "checkout", "-q", BRANCH)
    later = _commit(work, "ledger/other.py", "other\n")
    _git(work, "push", "-q", "origin", BRANCH)
    push = subprocess.run(
        [
            "git",
            "-c",
            "core.hooksPath=/dev/null",
            "push",
            f"--force-with-lease=refs/heads/{BRANCH}:{moved}",
            "origin",
            f"{new}:refs/heads/{BRANCH}",
        ],
        cwd=job,
        env=ENV,
        capture_output=True,
        text=True,
    )
    assert push.returncode != 0
    assert "stale info" in push.stderr
    assert _git(work, "ls-remote", "origin", BRANCH).split()[0] == later


def test_refuses_workflow_changes_in_range(tmp_path: Path) -> None:
    # The branch's own commits change a workflow file: the token can't push that, so the
    # job hands it to the agent path instead of trying.
    work, job = _repos(tmp_path)
    head = _branch(work, ("ledger/rules.py", "rule\n"), (".github/workflows/ci.yml", "on: x\n"))
    _staging(work, "ledger/views.py", "view\n")
    result = _rebase(job, head)
    assert result.returncode == 5, result.stderr
    assert result.stdout == ""
    assert ".github/workflows/ci.yml" in result.stderr

    # A file moved into .github/workflows/ counts too: renames aren't followed.
    work, job = _repos(tmp_path / "b")
    _git(work, "checkout", "-q", "-b", BRANCH)
    (work / ".github" / "workflows").mkdir(parents=True)
    _git(work, "mv", "ledger/models.py", ".github/workflows/models.yml")
    _git(work, "commit", "-q", "-m", "Move it")
    head = _git(work, "rev-parse", "HEAD")
    _git(work, "push", "-q", "origin", BRANCH)
    _git(work, "checkout", "-q", "staging")
    _staging(work, "insights/views.py", "view\n")
    assert _rebase(job, head).returncode == 5

    # Staging's own workflow changes aren't the branch's, so they don't stop it.
    work, job = _repos(tmp_path / "c")
    head = _branch(work, ("ledger/rules.py", "rule\n"))
    _staging(work, ".github/workflows/ci.yml", "on: push\n")
    _staging(work, "ledger/views.py", "view\n")
    assert _rebase(job, head).returncode == 0


def test_review_carried_only_when_commits_unchanged(tmp_path: Path) -> None:
    # Unchanged: staging's change is far from the branch's, so every patch is the same.
    work, job = _repos(tmp_path)
    head = _branch(work, ("ledger/models.py", _edit(15, "branch")), ("ledger/rules.py", "r\n"))
    _staging(work, "ledger/models.py", _edit(2, "staging"))
    result = _rebase(job, head)
    assert result.returncode == 0, result.stderr
    assert _same(job, head, result.stdout.strip()) == 0

    # Changed: staging edited the lines next to the branch's. The rebase still applies
    # cleanly, but the patch the review read isn't the patch that would merge.
    work, job = _repos(tmp_path / "b")
    head = _branch(work, ("ledger/models.py", _edit(10, "branch")), ("ledger/rules.py", "r\n"))
    _staging(work, "ledger/models.py", _edit(8, "staging"))
    result = _rebase(job, head)
    assert result.returncode == 0, result.stderr
    assert _same(job, head, result.stdout.strip()) != 0

    # Changed: staging already has one of the branch's commits, so the rebase drops it.
    work, job = _repos(tmp_path / "c")
    head = _branch(work, ("ledger/rules.py", "r\n"), ("ledger/match.py", "m\n"))
    _commit(work, "ledger/rules.py", "r\n", "Same change, picked onto staging")
    _git(work, "push", "-q", "origin", "staging")
    result = _rebase(job, head)
    assert result.returncode == 0, result.stderr
    new = result.stdout.strip()
    assert _git(job, "rev-list", "--count", f"origin/staging..{new}") == "1"
    assert _same(job, head, new) != 0

    # A commit compared with itself is unchanged; a missing one fails closed.
    assert _same(job, head, head) == 0
    assert _same(job, head, "0" * 40) != 0


def test_branch_gitattributes_cannot_hide_changes(tmp_path: Path) -> None:
    # The branch's own .gitattributes must not steer the rebase or the comparison.
    # merge=union would merge a real conflict by keeping both sides' lines.
    work, job = _repos(tmp_path)
    head = _branch(
        work,
        (".gitattributes", "* -diff merge=union\n"),
        ("ledger/models.py", _edit(5, "branch")),
    )
    _staging(work, "ledger/models.py", _edit(5, "staging"))
    result = _rebase(job, head)
    assert result.returncode == 3, result.stderr

    # -diff makes every patch "Binary files differ", which would compare equal however the
    # change around it moved. The context did change, so the review isn't carried.
    work, job = _repos(tmp_path / "b")
    head = _branch(work, (".gitattributes", "* -diff\n"), ("ledger/models.py", _edit(10, "branch")))
    _staging(work, "ledger/models.py", _edit(8, "staging"))
    result = _rebase(job, head)
    assert result.returncode == 0, result.stderr
    # same-commits.sh guards itself too, whatever rebase-clean.sh left behind. The job
    # checkout is now at the new head, so the branch's .gitattributes is in its tree.
    (Path(_git(job, "rev-parse", "--absolute-git-dir")) / "info" / "attributes").unlink()
    assert (job / ".gitattributes").exists()
    assert _same(job, head, result.stdout.strip()) != 0


def test_quoted_workflow_paths_are_still_workflow_paths(tmp_path: Path) -> None:
    # git quotes unusual paths ("\303\251", "a\"b"), which would hide the directory prefix.
    for i, name in enumerate(("café.yml", 'a"b.yml', "tab\there.yml")):
        work, job = _repos(tmp_path / str(i))
        head = _branch(work, ("ledger/rules.py", "rule\n"), (f".github/workflows/{name}", "x\n"))
        _staging(work, "ledger/views.py", "view\n")
        result = _rebase(job, head)
        assert result.returncode == 5, (name, result.stderr)
