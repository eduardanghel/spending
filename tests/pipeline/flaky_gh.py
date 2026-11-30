"""Make a test's fake gh fail on one kind of call, a set number of times, before it answers.

`make_flaky(bin_dir, "issue list", times)` moves the fake gh in bin_dir aside and puts a
wrapper in its place. The first `times` calls whose first two arguments are "issue list"
fail with a 502 on stderr, as GitHub's API does for a moment. Every other call goes
straight to the fake.
"""

from pathlib import Path

ERROR = "HTTP 502: Bad Gateway (https://api.github.com/graphql)"

WRAPPER = r"""#!/usr/bin/env python3
import os, sys
from pathlib import Path

args = sys.argv[1:]
left = Path({counter!r})
if " ".join(args[:2]) == {verb!r} and int(left.read_text()) > 0:
    left.write_text(str(int(left.read_text()) - 1))
    print({error!r}, file=sys.stderr)
    sys.exit(1)
os.execv({real!r}, [{real!r}, *args])
"""


def make_flaky(bin_dir: Path, verb: str, times: int, error: str = ERROR) -> Path:
    """Wrap bin_dir/gh. Returns the file holding how many failures are left.

    `error` is what the failing calls print, a 502 unless the test wants another answer.
    """
    real = bin_dir / "gh-real"
    (bin_dir / "gh").rename(real)
    counter = bin_dir / "gh-failures-left"
    counter.write_text(str(times))
    wrapper = WRAPPER.format(counter=str(counter), verb=verb, error=error, real=str(real))
    (bin_dir / "gh").write_text(wrapper)
    (bin_dir / "gh").chmod(0o755)
    return counter
