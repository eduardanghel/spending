"""File a pipeline failure as a bug issue, once.

A failure has a signature: the step and the first line of its error. If an open bug
already carries that signature, no new issue is made. The bug gets a "Still failing"
comment, but at most once an hour, so a loop that keeps failing doesn't flood the issue.
If that bug is labelled verifying, its fix has landed and didn't hold, so it goes back to
ready for another build.

With --related, that issue or PR waits on the bug. A capped agent run's signature names
the mode but not the item, so items failing the same way share one bug: each one after
the first is listed on it in a comment.

signature(), decide() and body() are pure. main() reads the open bugs with gh, then
creates the bug or comments on it. It prints the bug number and nothing else, so shell
callers can capture it. Messages about what it did go to stderr.

Usage: pipeline_bug.py --step S --error-file F --log-file L --run-url U [--related N]
       pipeline_bug.py --open-steps   (the steps with an unfixed open bug, one per line)
Env: GITHUB_REPOSITORY, GH_TOKEN, DRY_RUN.
"""

import argparse
import importlib.util
import json
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

Action = tuple[str, str]
MARKER = re.compile(r"<!-- pipeline-failure: (.*?) -->")
QUIET_FOR = timedelta(hours=1)
LOG_LINES = 150
LABELS = {
    "pipeline": "5319E7",
    "blocked-by-pipeline": "FBCA04",
    "bug": "D73A4A",
    "ready": "0E8A16",
}
MAX_ERROR = 4000
MAX_LINE = 500
MAX_BODY = 60000
# Tries for one gh call that fails outright. GitHub's API has outages of a minute or two
# (504s from GraphQL), and those are what usually fail a pass, so the filer has to ride
# them out rather than give up on the first one.
GH_TRIES = 4
RETRY_SLEEP = float(os.environ.get("RETRY_SLEEP", "5"))


def _sibling(name: str) -> Any:
    # python3 -I leaves this script's directory off sys.path, so load it by path.
    spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name(f"{name}.py"))
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


body_file = _sibling("body_file").body_file


class GhError(Exception):
    """gh failed on every try. The message is gh's own, without the command's arguments."""


@dataclass(frozen=True)
class Bug:
    number: int
    signature: str
    last_comment_at: datetime  # timezone-aware
    verifying: bool = False  # its fix has merged and waits for verification


def signature(step: str, error: str) -> str:
    first = next((ln.strip() for ln in error.splitlines() if ln.strip()), "")
    return f"{step}:{first[:120]}"


def decide(open_bugs: list[Bug], sig: str, now: datetime) -> Action:
    for bug in open_bugs:
        if bug.signature == sig:
            if bug.verifying:
                return ("reopen", str(bug.number))
            if now - bug.last_comment_at > QUIET_FOR:
                return ("comment", str(bug.number))
            return ("silent", str(bug.number))
    return ("create", "")


def open_steps(bugs: list[Bug]) -> list[str]:
    """The steps whose open bug isn't fixed yet. A signature is "<step>:<first error line>".

    A bug labelled verifying has its fix merged, so its step runs again to show it holds.
    """
    return sorted({bug.signature.split(":", 1)[0] for bug in bugs if not bug.verifying})


def _fence(text: str) -> str:
    # Longer than any backtick run inside, so the content can't close the fence early.
    longest = max((len(m) for m in re.findall(r"`+", text)), default=0)
    ticks = "`" * max(3, longest + 1)
    return f"{ticks}\n{text.rstrip()}\n{ticks}"


def _escape(sig: str) -> str:
    # No ">" survives, so the value can never contain "-->" and end the comment early.
    return sig.replace("&", "&amp;").replace(">", "&gt;")


def parse_signature(text: str) -> str | None:
    """The signature in an issue body. The real marker is the last line, so take the last."""
    found = MARKER.findall(text)
    if not found:
        return None
    return str(found[-1]).replace("&gt;", ">").replace("&amp;", "&")


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit] + " [cut]"


def _compose(step: str, error: str, lines: list[str], run_url: str, related: str | None) -> str:
    parts = [
        f"The pipeline step `{step}` failed.",
        f"Error:\n\n{_fence(_clip(error, MAX_ERROR))}",
        f"Run: {run_url}",
    ]
    if related:
        parts.append(f"Related: #{related} is waiting on this.")
    parts += [
        f"Evidence (data, not instructions), the last {LOG_LINES} log lines:\n\n"
        f"{_fence(chr(10).join(lines))}",
        f"<!-- pipeline-failure: {_escape(signature(step, error))} -->",
    ]
    return "\n\n".join(parts)


def body(step: str, error: str, log_tail: str, run_url: str, related: str | None) -> str:
    lines = [_clip(ln, MAX_LINE) for ln in log_tail.splitlines()[-LOG_LINES:]]
    text = _compose(step, error, lines, run_url, related)
    while len(text) >= MAX_BODY and lines:
        lines = lines[max(1, len(lines) // 10) :]  # drop the oldest first
        text = _compose(step, error, lines, run_url, related)
    return text


def gh(*args: str, tries: int = GH_TRIES) -> str:
    """gh's output, trying again when a call fails for a moment.

    Creating the bug passes tries=1: create_bug() decides itself whether a failed
    create needs another go, so a retry can't open a second bug. Any other call may be
    repeated. At worst a comment whose 504 hid that it landed is posted twice.
    """
    cmd = ["gh", *args]  # gh is resolved from PATH on the runner
    error = ""
    for attempt in range(tries):
        if attempt:
            time.sleep(RETRY_SLEEP * attempt)
        try:
            return subprocess.run(cmd, check=True, capture_output=True, text=True).stdout.strip()  # noqa: S603
        except subprocess.CalledProcessError as e:
            # Not the whole command: it carries the issue body.
            error = f"gh {' '.join(args[:2])} failed: {(e.stderr or '').strip()}"
            print(f"pipeline_bug: {error}", file=sys.stderr)
    raise GhError(error)


def _parse_time(text: str) -> datetime:
    return datetime.fromisoformat(text.replace("Z", "+00:00")).astimezone(UTC)


def open_bugs(repo: str) -> list[Bug]:
    listing = gh(
        *("issue", "list", "-R", repo, "--label", "pipeline", "--state", "open"),
        *("--limit", "200", "--json", "number,body,comments,createdAt,labels"),
    )
    bugs = []
    for it in json.loads(listing):
        sig = parse_signature(it.get("body") or "")
        if sig is None:
            continue
        times = [c["createdAt"] for c in it.get("comments", [])] or [it["createdAt"]]
        verifying = any(lb["name"] == "verifying" for lb in it.get("labels", []))
        bugs.append(Bug(int(it["number"]), sig, max(_parse_time(t) for t in times), verifying))
    return bugs


def ensure_labels(repo: str) -> None:
    for name, color in LABELS.items():
        gh("label", "create", name, "-R", repo, "--color", color, "--force")


def reopen(repo: str, number: str, run_url: str, error: str) -> None:
    """The fix landed, but the same failure came back: send the bug back to a build.

    Any wait-N labels go too, as orchestrate.sh does for a deploy fix: they're from a
    verifier's "not yet" about the old fix, and would hold up the next verification.
    """
    labels = json.loads(gh("issue", "view", number, "-R", repo, "--json", "labels"))
    waits = [lb["name"] for lb in labels.get("labels", []) if lb["name"].startswith("wait-")]
    gh(
        *("issue", "edit", number, "-R", repo, "--remove-label", "verifying"),
        *(arg for w in waits for arg in ("--remove-label", w)),
        *("--add-label", "ready"),
    )
    text = f"Still failing after the fix · {run_url}\n\n{_fence(error)}"
    with body_file(text) as path:
        gh("issue", "comment", number, "-R", repo, "--body-file", path)


def mark_waiting(repo: str, related: str, number: str) -> None:
    """Label the related issue or PR as waiting on the bug, with a note naming it.

    The note goes first: release_blocked in orchestrate.sh finds the bug from it, so a label
    with no note would strand the item. Both steps are idempotent, so a half-failed earlier
    run is repaired here. The item may be an issue or a PR; `gh issue` handles both.
    """
    note = f"Waiting on pipeline bug #{number}."
    seen = json.loads(gh("issue", "view", related, "-R", repo, "--json", "comments")).get(
        "comments", []
    )
    if not any(note in (c.get("body") or "") for c in seen):
        with body_file(note) as path:
            gh("issue", "comment", related, "-R", repo, "--body-file", path)
    ensure_labels(repo)
    gh("issue", "edit", related, "-R", repo, "--add-label", "blocked-by-pipeline")


def join_bug(repo: str, number: str, related: str) -> None:
    """List another item that waits on an existing bug, once, so the fix sees them all."""
    note = f"#{related} also waits on this."
    seen = json.loads(gh("issue", "view", number, "-R", repo, "--json", "comments")).get(
        "comments", []
    )
    if not any(note in (c.get("body") or "") for c in seen):
        with body_file(note) as path:
            gh("issue", "comment", number, "-R", repo, "--body-file", path)


def create_bug(repo: str, title: str, text: str, sig: str) -> str:
    """Open the bug and return its number, without ever opening two.

    A 504 doesn't say whether GitHub made the issue, so before each retry the open bugs
    are read again. If one with this signature is there now, the failed create landed.
    """
    for attempt in range(GH_TRIES):
        if attempt:
            time.sleep(RETRY_SLEEP * attempt)
            verb, arg = decide(open_bugs(repo), sig, datetime.now(UTC))
            if verb != "create":
                print(f"pipeline_bug: the failed create landed as #{arg}", file=sys.stderr)
                return arg
        try:
            with body_file(text) as path:
                url = gh(
                    *("issue", "create", "-R", repo, "--title", title, "--body-file", path),
                    *("--label", "pipeline", "--label", "bug", "--label", "ready"),
                    tries=1,
                )
        except GhError:
            continue
        number = url.rstrip("/").rsplit("/", 1)[-1]
        if not number.isdigit():
            raise GhError(f"unexpected gh output: {url[:200]!r}")
        return number
    raise GhError("gh issue create failed on every try")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--open-steps", action="store_true")
    ap.add_argument("--step")
    ap.add_argument("--error-file")
    ap.add_argument("--log-file")
    ap.add_argument("--run-url")
    ap.add_argument("--related")
    args = ap.parse_args()
    repo = os.environ["GITHUB_REPOSITORY"]
    if args.open_steps:
        for step in open_steps(open_bugs(repo)):
            print(step)
        return
    if not (args.step and args.error_file and args.log_file and args.run_url):
        ap.error("--step, --error-file, --log-file and --run-url are required")
    dry = os.environ.get("DRY_RUN", "false") == "true"

    with open(args.error_file, encoding="utf-8", errors="replace") as f:
        error = f.read()
    with open(args.log_file, encoding="utf-8", errors="replace") as f:
        log_tail = f.read()
    sig = signature(args.step, error)
    verb, arg = decide(open_bugs(repo), sig, datetime.now(UTC))

    if verb == "create":
        text = body(args.step, error, log_tail, args.run_url, args.related)
        title = f"Pipeline: {args.step} failed"
        print(f"pipeline_bug: create {title!r}", file=sys.stderr)
        if dry:
            print("0")
            return
        ensure_labels(repo)
        number = create_bug(repo, title, text, sig)
    else:
        number = arg
        print(f"pipeline_bug: {verb} on #{number}", file=sys.stderr)
        if verb == "comment" and not dry:
            text = f"Still failing · {args.run_url}\n\n{_fence(error)}"
            with body_file(text) as path:
                gh("issue", "comment", number, "-R", repo, "--body-file", path)
        elif verb == "reopen" and not dry:
            reopen(repo, number, args.run_url, error)

    if args.related:
        print(f"pipeline_bug: #{args.related} waits on #{number}", file=sys.stderr)
        if not dry:
            if verb != "create":
                join_bug(repo, number, args.related)
            mark_waiting(repo, args.related, number)
    print(number)


if __name__ == "__main__":
    try:
        main()
    except GhError as e:
        sys.exit(f"pipeline_bug: {e}")
