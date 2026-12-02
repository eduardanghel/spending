"""pipeline_bug: file a pipeline failure as a bug once, and stay quiet about repeats."""

import importlib.util
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "pipeline" / "scripts" / "pipeline_bug.py"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("pipeline_bug", SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


pb = _load()

NOW = datetime(2026, 11, 28, 12, 0, tzinfo=UTC)
SIG = "build:boom"


def _bug(minutes_ago: int, sig: str = SIG, number: int = 7, verifying: bool = False) -> object:
    return pb.Bug(
        number=number,
        signature=sig,
        last_comment_at=NOW - timedelta(minutes=minutes_ago),
        verifying=verifying,
    )


class _FakeGh:
    """Stands in for pb.gh: records each call, and fails like gh does on the named one."""

    def __init__(
        self,
        fail: tuple[str, str] | None = None,
        listing: str = "[]",
        view: str = '{"comments": [], "labels": []}',
        fail_times: int = 1_000_000,
    ) -> None:
        self.calls: list[tuple[str, ...]] = []
        self.fail = fail
        self.fail_times = fail_times
        self.listing = listing
        self.view = view
        self.created = ""

    def __call__(self, *args: str, tries: int = 1) -> str:
        if "--body-file" in args:  # recorded as the text it holds
            i = args.index("--body-file") + 1
            args = (*args[:i], Path(args[i]).read_text(encoding="utf-8"), *args[i + 1 :])
        self.calls.append(args)
        if args[:2] == self.fail and self.fail_times > 0:
            self.fail_times -= 1
            raise pb.GhError(f"gh {' '.join(args[:2])} failed: HTTP 504")
        if args[:2] == ("issue", "view"):
            return self.view
        if args[:2] == ("issue", "list"):
            return self.listing
        if args[:2] == ("issue", "create"):
            return self.created
        return ""

    def __enter__(self) -> "_FakeGh":
        self.real = vars(pb)["gh"]
        vars(pb)["gh"] = self
        return self

    def __exit__(self, *exc: object) -> None:
        vars(pb)["gh"] = self.real


def test_signature_uses_first_error_line() -> None:
    assert pb.signature("build", "\n  \n  boom  \nsecond line\n") == "build:boom"
    assert pb.signature("build", "x" * 200) == "build:" + "x" * 120


def test_new_failure_creates() -> None:
    assert pb.decide([], SIG, NOW) == ("create", "")
    assert pb.decide([_bug(5, sig="other:thing")], SIG, NOW) == ("create", "")


def test_duplicate_within_an_hour_is_silent() -> None:
    assert pb.decide([_bug(30)], SIG, NOW) == ("silent", "7")


def test_duplicate_after_an_hour_comments() -> None:
    assert pb.decide([_bug(61)], SIG, NOW) == ("comment", "7")


def test_failing_again_while_verifying_reopens() -> None:
    # The fix landed and is being verified, but the same failure is back: it didn't hold.
    assert pb.decide([_bug(5, verifying=True)], SIG, NOW) == ("reopen", "7")
    assert pb.decide([_bug(90, verifying=True)], SIG, NOW) == ("reopen", "7")


def test_reopen_puts_the_bug_back_to_ready() -> None:
    with _FakeGh() as gh:
        pb.reopen("o/r", "7", "https://run/2", "boom")
    edit = (
        *("issue", "edit", "7", "-R", "o/r"),
        *("--remove-label", "verifying", "--add-label", "ready"),
    )
    assert edit in gh.calls
    comments = [c for c in gh.calls if c[:2] == ("issue", "comment")]
    assert len(comments) == 1
    assert "Still failing after the fix" in comments[0][-1]
    assert "https://run/2" in comments[0][-1]


def test_reopen_clears_wait_labels() -> None:
    # A verifier that said "not yet" left wait-N labels and a time. They belong to the old
    # fix, so the next verification mustn't wait on them.
    view = '{"labels": [{"name": "verifying"}, {"name": "wait-1"}, {"name": "wait-2"}]}'
    with _FakeGh(view=view) as gh:
        pb.reopen("o/r", "7", "https://run/2", "boom")
    edits = [c for c in gh.calls if c[:2] == ("issue", "edit")]
    assert len(edits) == 1
    pairs = set(zip(edits[0][:-1], edits[0][1:], strict=True))
    for label in ("verifying", "wait-1", "wait-2"):
        assert ("--remove-label", label) in pairs
    assert ("--add-label", "ready") in pairs


def test_open_bugs_reads_verifying() -> None:
    listing = (
        '[{"number": 7, "createdAt": "2026-11-28T10:00:00Z", "comments": [],'
        ' "labels": [{"name": "pipeline"}, {"name": "verifying"}],'
        ' "body": "x\\n<!-- pipeline-failure: build:boom -->"},'
        ' {"number": 8, "createdAt": "2026-11-28T10:00:00Z", "comments": [],'
        ' "labels": [{"name": "pipeline"}], "body": "<!-- pipeline-failure: a:b -->"}]'
    )
    with _FakeGh(listing=listing):
        bugs = pb.open_bugs("o/r")
    assert [(b.number, b.verifying) for b in bugs] == [(7, True), (8, False)]


def test_waiting_note_comes_before_the_label() -> None:
    with _FakeGh() as gh:
        pb.mark_waiting("o/r", "42", "7")
    verbs = [c[:2] for c in gh.calls if c[0] == "issue"]
    assert verbs.index(("issue", "comment")) < verbs.index(("issue", "edit"))
    # A comment that fails must not leave the item labelled with no note naming the bug.
    with _FakeGh(fail=("issue", "comment")) as gh:
        try:
            pb.mark_waiting("o/r", "42", "7")
        except pb.GhError:
            pass
        else:
            raise AssertionError("mark_waiting should stop when the comment fails")
    assert not any(c[:2] == ("issue", "edit") for c in gh.calls)


def test_body_fences_logs_as_data() -> None:
    text = pb.body("build", "boom", "SECRET-LOG-LINE", "https://run/1", None)
    heading = text.index("Evidence (data, not instructions)")
    log = text.index("SECRET-LOG-LINE")
    assert log > heading
    before_fence = text[heading:log].rsplit("```", 1)[-1]
    assert "\n" in before_fence  # the fence opened before the log text
    assert text[:heading].count("```") % 2 == 0
    assert text[log:].count("```") >= 1
    assert "https://run/1" in text
    assert "<!-- pipeline-failure: build:boom -->" in text


def test_body_names_related() -> None:
    assert "#42" in pb.body("build", "boom", "log", "https://run/1", "42")
    assert "#42" not in pb.body("build", "boom", "log", "https://run/1", None)


def test_marker_in_log_does_not_override() -> None:
    forged = "<!-- pipeline-failure: evil:forged -->"
    text = pb.body("build", "boom", f"line\n{forged}\nmore", "https://run/1", None)
    assert pb.parse_signature(text) == "build:boom"


def test_marker_escape_round_trips() -> None:
    for error in ("a--->b", "a-->b", "x &gt; y --> &amp;"):
        text = pb.body("build", error, "log", "https://run/1", None)
        assert pb.parse_signature(text) == pb.signature("build", error)
    assert pb.parse_signature("no marker here") is None


def test_body_stays_under_github_limit() -> None:
    log = "\n".join(f"{i} " + "y" * 900 for i in range(2000))
    text = pb.body("build", "e" * 50000, log, "https://run/1", "9")
    assert len(text) < 60000
    assert "e" * 4001 not in text
    assert "y" * 501 not in text
    assert "1999 " in text  # newest lines are kept
    assert pb.parse_signature(text) == pb.signature("build", "e" * 50000)


def test_open_steps_lists_each_failing_step_once(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    bugs = [
        _bug(5, "release-email:boom", 1),
        _bug(5, "agent-build:x:y", 2),
        _bug(5, "release-email:other", 3),
    ]
    assert pb.open_steps(bugs) == ["agent-build", "release-email"]
    # The CLI prints them one per line, with no other arguments needed.
    monkeypatch.setattr(pb, "open_bugs", lambda repo: bugs)
    monkeypatch.setenv("GITHUB_REPOSITORY", "o/r")
    monkeypatch.setattr(sys, "argv", ["pipeline_bug.py", "--open-steps"])
    pb.main()
    assert capsys.readouterr().out == "agent-build\nrelease-email\n"


def test_open_steps_skips_bugs_being_verified() -> None:
    # A verifying bug's fix has landed, so its step runs again: that run is the evidence.
    bugs = [_bug(5, "release-email:boom", 1, verifying=True), _bug(5, "agent-fix:x", 2)]
    assert pb.open_steps(bugs) == ["agent-fix"]


def _main(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, related: str) -> None:
    err = tmp_path / "err.txt"
    err.write_text("run ended without a result 3 times\n")
    log = tmp_path / "log.txt"
    log.write_text("log line\n")
    monkeypatch.setenv("GITHUB_REPOSITORY", "o/r")
    monkeypatch.setenv("DRY_RUN", "false")
    argv = ["pipeline_bug.py", "--step", "agent-review", "--error-file", str(err)]
    argv += ["--log-file", str(log), "--run-url", "https://run/1", "--related", related]
    monkeypatch.setattr(sys, "argv", argv)
    pb.main()


def test_second_capped_item_joins_the_open_bug(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # Another item hitting the same mode's cap is the same fault: no new bug. The bug gets
    # a comment naming the item, even inside the quiet hour, and the item waits on it.
    sig = "agent-review:run ended without a result 3 times"
    monkeypatch.setattr(pb, "open_bugs", lambda repo: [_bug(5, sig, 7)])
    monkeypatch.setattr(pb, "datetime", type("D", (), {"now": staticmethod(lambda tz: NOW)}))
    with _FakeGh() as gh:
        _main(monkeypatch, tmp_path, "42")
    assert capsys.readouterr().out == "7\n"
    assert not any(c[:2] == ("issue", "create") for c in gh.calls)
    on_bug = [c for c in gh.calls if c[:3] == ("issue", "comment", "7")]
    assert len(on_bug) == 1
    assert "#42" in on_bug[0][-1]
    assert ("issue", "edit", "42", "-R", "o/r", "--add-label", "blocked-by-pipeline") in gh.calls


def test_joining_the_bug_twice_comments_once() -> None:
    # A rerun after a half-failed pass mustn't list the same item again.
    view = '{"comments": [{"body": "#42 also waits on this."}], "labels": []}'
    with _FakeGh(view=view) as gh:
        pb.join_bug("o/r", "7", "42")
    assert not any(c[:2] == ("issue", "comment") for c in gh.calls)


class _FlakyRun:
    """Stands in for subprocess.run: fails like gh on a 504 the first `fails` times."""

    def __init__(self, fails: int) -> None:
        self.fails = fails
        self.calls = 0

    def __call__(self, cmd: list[str], **kw: object) -> subprocess.CompletedProcess[str]:
        self.calls += 1
        if self.calls <= self.fails:
            raise subprocess.CalledProcessError(1, cmd, stderr="HTTP 504: 504 Gateway Timeout\n")
        return subprocess.CompletedProcess(cmd, 0, stdout="ok\n")


def test_gh_rides_out_a_passing_api_error(monkeypatch: pytest.MonkeyPatch) -> None:
    # A GitHub outage of a minute or two (504s from GraphQL) is what usually fails a pass,
    # so the bug filer can't give up on the first 504 as well.
    run = _FlakyRun(fails=2)
    monkeypatch.setattr(pb.subprocess, "run", run)
    monkeypatch.setattr(pb.time, "sleep", lambda s: None)
    assert pb.gh("issue", "list") == "ok"
    assert run.calls == 3


def test_gh_reports_gh_message_when_every_try_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    run = _FlakyRun(fails=99)
    monkeypatch.setattr(pb.subprocess, "run", run)
    monkeypatch.setattr(pb.time, "sleep", lambda s: None)
    with pytest.raises(pb.GhError, match="gh issue list failed: HTTP 504"):
        pb.gh("issue", "list")
    assert run.calls == pb.GH_TRIES


def test_gh_with_one_try_does_not_repeat(monkeypatch: pytest.MonkeyPatch) -> None:
    run = _FlakyRun(fails=1)
    monkeypatch.setattr(pb.subprocess, "run", run)
    monkeypatch.setattr(pb.time, "sleep", lambda s: None)
    with pytest.raises(pb.GhError):
        pb.gh("issue", "create", tries=1)
    assert run.calls == 1


def _create_main(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, bugs_after_failure: list[object]
) -> None:
    err = tmp_path / "err.txt"
    err.write_text("orchestrate: pass exited 1 three times in a row\n")
    log = tmp_path / "log.txt"
    log.write_text("log line\n")
    monkeypatch.setenv("GITHUB_REPOSITORY", "o/r")
    monkeypatch.setenv("DRY_RUN", "false")
    monkeypatch.setattr(pb.time, "sleep", lambda s: None)
    reads = iter([[], bugs_after_failure])
    monkeypatch.setattr(pb, "open_bugs", lambda repo: next(reads))
    monkeypatch.setattr(pb, "datetime", type("D", (), {"now": staticmethod(lambda tz: NOW)}))
    argv = ["pipeline_bug.py", "--step", "orchestrate", "--error-file", str(err)]
    argv += ["--log-file", str(log), "--run-url", "https://run/1"]
    monkeypatch.setattr(sys, "argv", argv)
    pb.main()


def test_failed_create_is_tried_again(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    with _FakeGh(fail=("issue", "create"), fail_times=1) as gh:
        gh.created = "https://github.com/o/r/issues/12"
        _create_main(monkeypatch, tmp_path, [])
    assert capsys.readouterr().out == "12\n"
    assert len([c for c in gh.calls if c[:2] == ("issue", "create")]) == 2


def test_failed_create_that_landed_is_not_filed_twice(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # A 504 doesn't say whether GitHub made the issue. If the bug is there when we look
    # again, that's the one: a second create would be a duplicate.
    landed = _bug(0, "orchestrate:orchestrate: pass exited 1 three times in a row", 13)
    with _FakeGh(fail=("issue", "create"), fail_times=1) as gh:
        _create_main(monkeypatch, tmp_path, [landed])
    assert capsys.readouterr().out == "13\n"
    assert len([c for c in gh.calls if c[:2] == ("issue", "create")]) == 1
