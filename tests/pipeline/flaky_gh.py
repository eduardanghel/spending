"""Make a test's fake gh fail on one kind of call, a set number of times, before it answers.

`make_flaky(bin_dir, "issue list", times)` moves the fake gh in bin_dir aside and puts a
wrapper in its place. The first `times` calls whose first two arguments are "issue list"
fail with a 502 on stderr, as GitHub's API does for a moment. Every other call goes
straight to the fake.

Wrappers stack: wrap twice and the second wrapper's failures come first, then the first's.
That is how a test gets a 502 on one try and a different answer on the next.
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
    The first wrapper's files are gh-real and gh-failures-left; a stacked one adds -2, -3.
    """
    layer = 1
    while (bin_dir / f"gh-real{_suffix(layer)}").exists():
        layer += 1
    real = bin_dir / f"gh-real{_suffix(layer)}"
    (bin_dir / "gh").rename(real)
    counter = bin_dir / f"gh-failures-left{_suffix(layer)}"
    counter.write_text(str(times))
    wrapper = WRAPPER.format(counter=str(counter), verb=verb, error=error, real=str(real))
    (bin_dir / "gh").write_text(wrapper)
    (bin_dir / "gh").chmod(0o755)
    return counter


def _suffix(layer: int) -> str:
    return "" if layer == 1 else f"-{layer}"
