"""The commit-msg hook gives the same verdict however it's started, and leaves no files.

Git runs the hook through its shebang, but agents sometimes check a message by hand with
`sh .githooks/commit-msg msg`. The shell then parsed the Python docstring, and its
`("Writing > Commits")` became a redirect that created an empty file in the working
directory, named after the rest of the docstring. A run's `git add -A` then committed it.
"""

import subprocess
from pathlib import Path

import pytest

HOOK = Path(__file__).resolve().parents[2] / ".githooks" / "commit-msg"

GOOD = (
    "Match card repayments before generic transfers\n\n"
    "A card repayment looks like any other transfer between own accounts. That\n"
    "double-counted the repayment as spend.\n"
)
BAD = "Fix stuff.\n"

STARTS = {
    "direct": [str(HOOK)],
    "sh": ["sh", str(HOOK)],
    "bash": ["bash", str(HOOK)],
}


@pytest.mark.parametrize("start", STARTS, ids=str)
@pytest.mark.parametrize(("message", "ok"), [(GOOD, True), (BAD, False)], ids=["good", "bad"])
def test_hook_verdict_and_no_stray_files(
    tmp_path: Path, start: str, message: str, ok: bool
) -> None:
    msg = tmp_path / "msg"
    msg.write_text(message)
    work = tmp_path / "work"
    work.mkdir()
    result = subprocess.run(
        [*STARTS[start], str(msg)], cwd=work, capture_output=True, text=True, timeout=30
    )
    assert list(work.iterdir()) == []
    assert (result.returncode == 0) is ok, result.stderr
    if not ok:
        assert "title ends with a period" in result.stderr
