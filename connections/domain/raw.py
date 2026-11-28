"""Pure helpers for raw provider payloads."""

import hashlib
import json
from typing import Any

# Top-level keys that change between reads of identical data: provider cache metadata and
# the hash itself.
_VOLATILE_KEYS = frozenset({"cache", "age", "content_hash"})


def content_hash(payload: dict[str, Any]) -> str:
    """SHA-256 hex of the canonical JSON of the payload, ignoring volatile top-level keys."""
    stable = {k: v for k, v in payload.items() if k not in _VOLATILE_KEYS}
    canonical = json.dumps(stable, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


def row_count(payload: dict[str, Any]) -> int:
    """Rows in a transactions envelope: the total length of its pages."""
    return sum(len(page) for page in payload.get("pages", []))
