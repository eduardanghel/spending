"""The runner host's files live under infra/, outside any package.

The supervisor runs on the host as a plain script, so the tests import it from its own
directory rather than turning infra/ into a package.
"""

import sys
from pathlib import Path

HOST = Path(__file__).resolve().parents[2] / "infra" / "runners" / "host"
if str(HOST) not in sys.path:
    sys.path.insert(0, str(HOST))
