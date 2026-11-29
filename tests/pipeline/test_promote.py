"""promote.sh against a throwaway bare repo and a fake gh. No network."""

import os
import stat
import subprocess
from dataclasses import dataclass
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / ".github" / "workflows" / "scripts" / "promote.sh"

FAKE_GH = """#!/usr/bin/env bash
case "$*" in
  *"run list"*deploy-staging.yml*) printf '%s' "$FAKE_DEPLOYED_SHA" ;;
  *"run list"*deploy-prod.yml*"--status success"*) printf '%s' "${FAKE_PROD_SHA:-}" ;;
  *"run list"*deploy-prod.yml*) printf '%s' "${FAKE_RUN_URL-https://example.test/runs/1}" ;;
  "workflow run"*) echo "$*" >> "$FAKE_GH_LOG" ;;
  "api --paginate repos/"*"/compare/main..."*) [ -z "${FAKE_COMPARE_FAILS:-}" ] || exit 1 ;;
  *) echo "fake gh: unexpected call: $*" >&2; exit 2 ;;
esac
"""


@dataclass
class Repo:
    bare: Path
    clone: Path
    gh_log: Path
    bin_dir: Path

    def git(self, *args: str, cwd: Path | None = None) -> str:
        out = subprocess.run(
            ["git", *args], cwd=cwd or self.clone, check=True, capture_output=True, text=True
        )
        return out.stdout.strip()

    def commit(self, name: str) -> str:
        (self.clone / name).write_text(name)
        self.git("add", name)
        self.git("commit", "-q", "-m", name)
        return self.git("rev-parse", "HEAD")

    def remote_main(self) -> str:
        return self.git("rev-parse", "refs/heads/main", cwd=self.bare)

    def run(self, deployed_sha: str, **extra: str) -> subprocess.CompletedProcess[str]:
        env = {
            **os.environ,
            "PATH": f"{self.bin_dir}{os.pathsep}{os.environ['PATH']}",
            "FAKE_DEPLOYED_SHA": deployed_sha,
            "FAKE_GH_LOG": str(self.gh_log),
            "GITHUB_REPOSITORY": "owner/name",
            "PROMOTE_YES": "1",
            "PROMOTE_WAIT": "0",
            **extra,
        }
        return subprocess.run(
            ["bash", str(SCRIPT)],
            cwd=self.clone,
            env=env,
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
        )

    def dispatched(self) -> list[str]:
        return self.gh_log.read_text().splitlines() if self.gh_log.exists() else []


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Repo:
    # The tests read refs straight out of a bare repo. Some machines (CI runners
    # included) set safe.bareRepository=explicit globally, which makes git refuse
    # that. Point every git subprocess at a config of our own so the result doesn't
    # depend on whoever runs the tests.
    git_config = tmp_path / "gitconfig"
    git_config.write_text("[safe]\n\tbareRepository = all\n")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(git_config))
    bare = tmp_path / "origin.git"
    clone = tmp_path / "clone"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    gh = bin_dir / "gh"
    gh.write_text(FAKE_GH)
    gh.chmod(gh.stat().st_mode | stat.S_IXUSR)
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], check=True)
    subprocess.run(["git", "clone", "-q", str(bare), str(clone)], check=True, capture_output=True)
    r = Repo(bare, clone, tmp_path / "gh.log", bin_dir)
    r.git("config", "user.email", "t@example.test")
    r.git("config", "user.name", "T")
    r.git("checkout", "-q", "-b", "main")
    r.commit("base")
    r.git("push", "-q", "origin", "main")
    return r


def _stage_two_ahead(repo: Repo) -> str:
    repo.git("checkout", "-q", "-b", "staging")
    repo.commit("one")
    sha = repo.commit("two")
    repo.git("push", "-q", "origin", "staging")
    return sha


def test_fast_forwards_and_dispatches(repo: Repo) -> None:
    sha = _stage_two_ahead(repo)
    result = repo.run(sha)
    assert result.returncode == 0, result.stderr
    assert repo.remote_main() == sha
    assert repo.dispatched() == ["workflow run deploy-prod.yml --ref main"]


def test_refuses_when_main_has_diverged(repo: Repo) -> None:
    sha = _stage_two_ahead(repo)
    repo.git("checkout", "-q", "main")
    repo.commit("hotfix")
    repo.git("push", "-q", "origin", "main")
    before = repo.remote_main()
    result = repo.run(sha)
    assert result.returncode == 1
    assert "can't fast-forward" in result.stdout + result.stderr
    assert repo.remote_main() == before
    assert repo.dispatched() == []


def test_nothing_new_to_promote(repo: Repo) -> None:
    _stage_two_ahead(repo)
    main = repo.remote_main()
    result = repo.run(main, FAKE_PROD_SHA=main)
    assert result.returncode == 0, result.stderr
    assert "already in prod" in result.stdout + result.stderr
    assert repo.remote_main() == main
    assert repo.dispatched() == []


def test_no_staging_deploy(repo: Repo) -> None:
    _stage_two_ahead(repo)
    before = repo.remote_main()
    result = repo.run("")
    assert result.returncode == 1
    assert "no successful staging deploy" in result.stdout + result.stderr
    assert repo.remote_main() == before
    assert repo.dispatched() == []


def test_refuses_without_confirmation(repo: Repo) -> None:
    sha = _stage_two_ahead(repo)
    before = repo.remote_main()
    result = repo.run(sha, PROMOTE_YES="")
    assert result.returncode == 1
    assert repo.remote_main() == before
    assert repo.dispatched() == []


def test_redeploys_when_prod_is_behind_main(repo: Repo) -> None:
    old_prod = repo.remote_main()
    sha = _stage_two_ahead(repo)
    repo.git("push", "-q", "origin", f"{sha}:refs/heads/main")
    for prod_sha in (old_prod, ""):
        repo.gh_log.unlink(missing_ok=True)
        result = repo.run(sha, FAKE_PROD_SHA=prod_sha)
        assert result.returncode == 0, result.stderr
        assert "main is ahead of prod" in result.stdout
        assert repo.remote_main() == sha
        assert repo.dispatched() == ["workflow run deploy-prod.yml --ref main"]


def test_redeploy_needs_confirmation(repo: Repo) -> None:
    sha = _stage_two_ahead(repo)
    repo.git("push", "-q", "origin", f"{sha}:refs/heads/main")
    result = repo.run(sha, FAKE_PROD_SHA="", PROMOTE_YES="")
    assert result.returncode == 1
    assert repo.dispatched() == []


def test_dry_run_changes_nothing(repo: Repo) -> None:
    sha = _stage_two_ahead(repo)
    before = repo.remote_main()
    result = repo.run(sha, DRY_RUN="true")
    assert result.returncode == 0, result.stderr
    assert "DRY_RUN" in result.stdout
    assert repo.remote_main() == before
    assert repo.dispatched() == []

    repo.git("push", "-q", "origin", f"{sha}:refs/heads/main")
    result = repo.run(sha, DRY_RUN="true", FAKE_PROD_SHA="")
    assert result.returncode == 0, result.stderr
    assert "main is ahead of prod" in result.stdout
    assert repo.dispatched() == []


def test_refuses_a_deployed_commit_missing_from_origin(repo: Repo) -> None:
    _stage_two_ahead(repo)
    before = repo.remote_main()
    missing = "0123456789abcdef0123456789abcdef01234567"
    result = repo.run(missing)
    assert result.returncode == 1
    assert f"staging's deployed commit {missing} isn't on origin" in result.stderr
    assert repo.remote_main() == before
    assert repo.dispatched() == []


def test_listing_is_best_effort(repo: Repo) -> None:
    sha = _stage_two_ahead(repo)
    result = repo.run(sha, FAKE_COMPARE_FAILS="1")
    assert result.returncode == 0, result.stderr
    assert "(couldn't list the PRs)" in result.stdout
    assert repo.remote_main() == sha
    assert repo.dispatched() == ["workflow run deploy-prod.yml --ref main"]


def test_prints_the_new_run_url(repo: Repo) -> None:
    sha = _stage_two_ahead(repo)
    result = repo.run(sha, FAKE_RUN_URL="https://example.test/runs/7")
    assert result.returncode == 0, result.stderr
    assert "https://example.test/runs/7" in result.stdout


def test_falls_back_to_the_actions_url(repo: Repo) -> None:
    sha = _stage_two_ahead(repo)
    result = repo.run(sha, FAKE_RUN_URL="")
    assert result.returncode == 0, result.stderr
    assert "https://github.com/owner/name/actions/workflows/deploy-prod.yml" in result.stdout
