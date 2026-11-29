"""Pure helpers for raw provider payloads and stored statement files."""

import base64
import binascii
import hashlib
import json
from collections.abc import Mapping
from datetime import date
from typing import Any

# Top-level keys that change between reads of identical data: provider cache metadata and
# the hash itself.
_VOLATILE_KEYS = frozenset({"cache", "age", "content_hash"})


def content_hash(payload: dict[str, Any]) -> str:
    """SHA-256 hex of the canonical JSON of the payload, ignoring volatile top-level keys.

    A stored file's hash is the file's own sha256 (spec S4.2), so a renamed copy of the
    same file hashes the same.
    """
    if "content_b64" in payload and isinstance(payload.get("sha256"), str):
        return str(payload["sha256"])
    stable = {k: v for k, v in payload.items() if k not in _VOLATILE_KEYS}
    canonical = json.dumps(stable, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


def row_count(payload: dict[str, Any]) -> int:
    """Rows in a transactions envelope: the total length of its pages."""
    return sum(len(page) for page in payload.get("pages", []))


def file_payload(
    *, format: str, filename: str, data: bytes, since: date, until: date
) -> dict[str, Any]:
    """The `RawRecord(kind="file")` payload for an uploaded statement (spec S4.2).

    `from` and `to` are ISO dates, like a transactions window's, so the normalise
    stage's `payload__to >= since` filter treats both kinds the same.
    """
    return {
        "format": format,
        "filename": filename,
        "sha256": hashlib.sha256(data).hexdigest(),
        "size": len(data),
        "content_b64": base64.b64encode(data).decode("ascii"),
        "from": since.isoformat(),
        "to": until.isoformat(),
    }


def file_bytes(payload: Mapping[str, Any]) -> bytes:
    """The stored file. Raises `ValueError` if the content is missing, isn't base64, or
    no longer matches its sha256."""
    encoded = payload.get("content_b64")
    if not isinstance(encoded, str):
        raise ValueError("file payload has no content")
    try:
        data = base64.b64decode(encoded, validate=True)
    except binascii.Error:
        raise ValueError("file payload content is not base64") from None
    if hashlib.sha256(data).hexdigest() != payload.get("sha256"):
        raise ValueError("file payload content does not match its sha256")
    return data
