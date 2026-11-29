import base64
import hashlib
import json
from datetime import date

import pytest

from connections.domain.raw import content_hash, file_bytes, file_payload, row_count


def test_content_hash_is_sha256_of_canonical_json() -> None:
    payload = {"b": [1, "2.50"], "a": {"y": 1, "x": None}}
    expected = hashlib.sha256(b'{"a":{"x":null,"y":1},"b":[1,"2.50"]}').hexdigest()
    assert content_hash(payload) == expected


def test_content_hash_ignores_key_order() -> None:
    assert content_hash({"a": 1, "b": 2}) == content_hash({"b": 2, "a": 1})


def test_content_hash_ignores_cache_age_and_its_own_field() -> None:
    base = {"pages": [[{"id": "t1"}]]}
    noisy = {**base, "cache": ["hit"], "age": [12], "content_hash": "stale"}
    assert content_hash(noisy) == content_hash(base)


def test_content_hash_only_strips_top_level_keys() -> None:
    assert content_hash({"pages": [{"age": 1}]}) != content_hash({"pages": [{}]})


def test_content_hash_changes_when_any_value_changes() -> None:
    assert content_hash({"amount": "10.00"}) != content_hash({"amount": "10.01"})


def test_content_hash_handles_non_ascii_stably() -> None:
    payload = {"name": "Café"}
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    assert content_hash(payload) == hashlib.sha256(canonical.encode()).hexdigest()


def test_row_count_sums_pages() -> None:
    assert row_count({"pages": [[{}, {}], [], [{}]]}) == 3


def test_row_count_without_pages_is_zero() -> None:
    assert row_count({}) == 0
    assert row_count({"pages": []}) == 0


def _file(data: bytes = b"synthetic statement\n") -> dict[str, object]:
    return file_payload(
        format="mt940",
        filename="october.sta",
        data=data,
        since=date(2026, 10, 2),
        until=date(2026, 10, 31),
    )


def test_file_payload_holds_the_file_and_its_dates() -> None:
    data = b"\xef\xbb\xbfsynthetic statement\r\n"
    payload = _file(data)
    assert payload == {
        "format": "mt940",
        "filename": "october.sta",
        "sha256": hashlib.sha256(data).hexdigest(),
        "size": len(data),
        "content_b64": base64.b64encode(data).decode("ascii"),
        "from": "2026-10-02",
        "to": "2026-10-31",
    }
    json.dumps(payload)  # storable in a JSONField as is
    assert file_bytes(payload) == data


def test_file_bytes_refuses_a_damaged_payload() -> None:
    payload = _file()
    with pytest.raises(ValueError):
        file_bytes({**payload, "content_b64": "not base64!"})
    with pytest.raises(ValueError):
        file_bytes({**payload, "content_b64": base64.b64encode(b"other").decode()})
    with pytest.raises(ValueError):
        file_bytes({k: v for k, v in payload.items() if k != "content_b64"})


def test_file_payload_hash_is_the_files_sha256() -> None:
    # Spec S4.2: a file record's content_hash is the file's sha256, so a renamed copy
    # of the same file hashes the same.
    payload = _file()
    assert content_hash(payload) == payload["sha256"]
    renamed = {**payload, "filename": "renamed.mt940"}
    assert content_hash(renamed) == payload["sha256"]
    assert row_count(payload) == 0
