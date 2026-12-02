"""A body or comment for gh, handed over as a file.

Linux refuses any one argument over 128 KiB, so a long body can't go on gh's command line
as `--body TEXT`: the exec fails with "Argument list too long". Every body the pipeline's
Python scripts write goes through `--body-file` instead:

    with body_file(text) as path:
        gh("issue", "comment", n, "-R", repo, "--body-file", path)

Scripts load this by path (python3 -I leaves their directory off sys.path):
    body_file = _sibling("body_file").body_file
"""

import tempfile
from collections.abc import Iterator
from contextlib import contextmanager


@contextmanager
def body_file(text: str) -> Iterator[str]:
    """The path of a temp file holding text, removed when the block ends."""
    with tempfile.NamedTemporaryFile("w", suffix=".md", encoding="utf-8") as f:
        f.write(text)
        f.flush()
        yield f.name
