"""The one shape a BankSync bank or account id may have.

The client's path allow-list and the parsers both use it, so an id that would be refused
as part of a URL is refused as data, with a `bad_response`, before anything is stored.
"""

import re

ID_PATTERN = r"[A-Za-z0-9_-]{1,128}"
ID_RE = re.compile(ID_PATTERN)
